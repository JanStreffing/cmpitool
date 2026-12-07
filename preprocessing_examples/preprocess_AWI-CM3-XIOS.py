#!/usr/bin/env python
"""In-memory replacement for preprocess_AWI-CM3-XIOS.sh (cmpitool input from AWI-CM3/AWI-ESM3 XIOS output), no cdo.

Usage (same positional arguments as the .sh):
    preprocess_AWI-CM3-XIOS.py ORIGDIR OUTDIR MODEL_NAME STARTY ENDY GRIDFILE [DELTMP] [FLUXSCALE] [--nproc N]
                               [--pl-freq 1m|6h]
    --pl-freq 6h replaces preprocess_AWI-CM3-XIOS_6h.sh (u and z from the 6-hourly pressure-level files).
      ORIGDIR    esm_tools outdata dir of the run (contains oifs/ and fesom/)
      OUTDIR     cmpi input directory (the seasonal files are written here)
      MODEL_NAME name used in the file names
      STARTY ENDY first and last year (whole calendar years are read, as in the .sh)
      GRIDFILE   FESOM2 grid description with lon/lat/lon_bnds/lat_bnds of the nodes (e.g. mesh.nc)
      DELTMP     accepted for compatibility and ignored: no temporary files are written
      FLUXSCALE  accumulation period in seconds for the OpenIFS fluxes (default 1, as in the .sh)

What the .sh does, and how this script reproduces it (all in memory, each input file read once):
  1. temp, salt (fesom/<var>.fesom.YYYY.nc, monthly, (time, nod2, nz)):
       .sh: cdo -intlevel,10,100,1000,4000 -setctomiss,0, per year; cdo cat of the years; cdo genycon,r180x91 with
            -setgrid,GRIDFILE (YAC first-order conservative); remap; splitlevel; yseasmean.
       BUG in the .sh: the per-year 'cdo cat' append segfaults for every year after the first, so the ocean fields
       silently keep the first year only. Here every year enters the seasonal sums.
       .py: zeros -> missing; linear interpolation between the two bracketing levels with cdo's missing-value rule
            (one neighbour missing: take the other if its weight is >= 0.5, else missing); seasonal running sums on
            the native mesh; conservative remap of the seasonal means.
  2. MLD3 (daily): .sh: cat, genycon + remap, *-1 -> mlotst, yseasmean. .py: seasonal sums of the daily values,
     remap, *-1.
  3. ssh (daily): .sh: cat, chname zos, setmissval,0 (zeros and fill values become missing, and the output fill value
     is 0), splitseas, timstd (population standard deviation over all days of the season, all years), genycon +
     remap. .py: seasonal sums and sums of squares of the valid days, std, remap; fill value 0, time_bnds kept.
     sst is concatenated by the .sh but never used (the tos output was removed); it is not read here.
  4. OpenIFS (oifs/atm_remapped_1m_<var>_YYYY-YYYY.nc, else ..._1m_<var>_1m_..., as oifs_file() of the .sh; monthly): ci, 2t, ttr, tcc, cp, lsp, 10u, 10v, and u at
     30000 Pa, z at 50000 Pa from the pl files (sellevel). .sh: cat, remapbil,r180x91, then
       siconc = ci*100, tas = 2t, clt = tcc*100, pr = (lsp + cp) / (FLUXSCALE/900), rlut = ttr / (-FLUXSCALE),
       uas = 10u, vas = 10v, ua = u, zg = z/9.807; yseasmean.
     (The pr scaling by FLUXSCALE/900 is the .sh's convention and is kept unchanged.)
     .py: seasonal sums on the source grid, bilinear remap of the seasonal means (the fields have no missing values,
     so remap and mean commute), same unit conversions.
  5. Seasons as cdo splitseas/yseasmean: DJF = Dec+Jan+Feb of all years, each time step weighted equally (no day
     weighting; the .sh has none). The month is taken from each file's time stamps (XIOS centred time).
  Output: <var>_<MODEL>_198912-201411_<level>_<SEAS>.nc with the same names, dimensions, coordinates (r180x91:
  lon 0..358, lat -90..90) and variable attributes as the .sh outputs. The .sh's intermediate files and its
  weights_*.nc are not written. Time stamps are cosmetic (cmpitool squeezes them away).

Remapping methods:
  - Conservative (FESOM): exact intersection areas of each node polygon (GRIDFILE lon_bnds/lat_bnds) with each 2-degree
    cell, computed by polygon clipping in the cylindrical equal-area plane (lon, sin(lat)). Areas of target cells are
    exact; source polygon edges are straight lines in that plane instead of the great-circle arcs YAC uses, which
    changes intersection areas by a tiny fraction for the small FESOM cells. Target value = sum(A_ij v_j) /
    sum(A_ij over valid j), missing where no valid source overlaps.
  - Bilinear (OpenIFS): bilinear in longitude and latitude with cyclic longitude. Rows beyond the source latitude
    range (lat = +-90; the source ends at +-89.86) take the nearest source row, and, as in cdo, the whole pole row
    gets the value of its first longitude (cdo searches in 3-D, where all pole points coincide).
"""
import argparse
import os
import sys
import time as _time
from multiprocessing import Pool

import cftime
import netCDF4 as nc
import numpy as np
from scipy import sparse

SEASONS = ["DJF", "MAM", "JJA", "SON"]
MONTH2SEAS = {12: 0, 1: 0, 2: 0, 3: 1, 4: 1, 5: 1, 6: 2, 7: 2, 8: 2, 9: 3, 10: 3, 11: 3}
TAG = "198912-201411"                                    # fixed in the .sh file names
OCE_LEVELS = [10.0, 100.0, 1000.0, 4000.0]
TLON = np.arange(0.0, 360.0, 2.0)                        # cdo r180x91
TLAT = np.arange(-90.0, 90.0 + 1e-9, 2.0)


# ------------------------------------------------------------------------------------------------------------------
# helpers
def log(*a):
    print(_time.strftime("%H:%M:%S"), *a, flush=True)


def seasons_of(tvar):
    dates = cftime.num2date(tvar[:], tvar.units, getattr(tvar, "calendar", "standard"))
    return np.array([MONTH2SEAS[d.month] for d in dates])


def oifs_file(origdir, var, year, freq="1m"):
    """As oifs_file() of the .sh: 48r1 name first (atm_remapped_1m_2t_1989-1989.nc), else the 43r3 name with the
    repeated frequency tag (atm_remapped_1m_2t_1m_1989-1989.nc). freq: 1m, 1m_pl, or 6h_pl (_6h.sh)."""
    y = f"{year:04d}-{year:04d}"
    f = f"{origdir}/oifs/atm_remapped_{freq}_{var}_{y}.nc"
    return f if os.path.exists(f) else f"{origdir}/oifs/atm_remapped_{freq}_{var}_{freq}_{y}.nc"


# ------------------------------------------------------------------------------------------------------------------
# per-year accumulation (run in worker processes; each returns seasonal sums for one file)
def acc_oifs(args):
    path, var, plev = args
    with nc.Dataset(path) as d:
        v = d[var]
        v.set_auto_mask(False)
        seas = seasons_of(d["time_counter"])
        if plev is not None:
            k = int(np.where(np.isclose(d["pressure_levels"][:], plev))[0][0])
        s = np.zeros((4,) + v.shape[-2:])
        n = np.zeros(4)
        for t in range(v.shape[0]):
            x = v[t, k] if plev is not None else v[t]
            s[seas[t]] += x
            n[seas[t]] += 1
    return s, n


def acc_oce3d(args):
    path, var, idx, w = args                              # idx (nlev2, 2), w (nlev2, 2) vertical interpolation
    need = np.unique(idx)
    with nc.Dataset(path) as d:
        v = d[var]
        v.set_auto_mask(False)
        fill = getattr(v, "_FillValue", None)
        seas = seasons_of(d["time"])
        nn = v.shape[1]
        s = np.zeros((4, nn, len(OCE_LEVELS)))
        n = np.zeros((4, nn, len(OCE_LEVELS)), dtype=np.int32)
        for t in range(v.shape[0]):
            slab = v[t, :, need[0]:need[-1] + 1].astype(np.float64)      # (nod2, levels needed)
            miss = slab == 0.0                                          # setctomiss,0
            if fill is not None:
                miss |= slab == fill
            for L in range(len(OCE_LEVELS)):
                i1, i2 = idx[L] - need[0]
                w1, w2 = w[L]
                a, b = slab[:, i1], slab[:, i2]
                ma, mb = miss[:, i1], miss[:, i2]
                ww1 = np.where(ma, 0.0, w1)
                ww2 = np.where(mb, 0.0, w2)
                out = a * ww1 + b * ww2
                ok = ~(ma | mb)
                only_b = ma & ~mb & (w2 >= 0.5)
                only_a = mb & ~ma & (w1 >= 0.5)
                out = np.where(only_b, b, np.where(only_a, a, out))
                valid = ok | only_a | only_b
                s[seas[t], :, L] += np.where(valid, out, 0.0)
                n[seas[t], :, L] += valid
    return s, n


def acc_oce2d(args):
    path, var, mode = args                                # mode 'mean' (MLD3) or 'std' (ssh, zeros missing)
    with nc.Dataset(path) as d:
        v = d[var]
        v.set_auto_mask(False)
        fill = getattr(v, "_FillValue", None)
        seas = seasons_of(d["time"])
        nn = v.shape[1]
        s = np.zeros((4, nn))
        q = np.zeros((4, nn)) if mode == "std" else None
        n = np.zeros((4, nn), dtype=np.int32)
        for t0 in range(0, v.shape[0], 31):              # read a month-sized block at a time
            blk = v[t0:t0 + 31].astype(np.float64)
            for k in range(blk.shape[0]):
                x = blk[k]
                valid = np.ones(nn, bool) if fill is None else (x != fill)
                if mode == "std":
                    valid &= x != 0.0                     # setmissval,0
                x = np.where(valid, x, 0.0)
                si = seas[t0 + k]
                s[si] += x
                n[si] += valid
                if q is not None:
                    q[si] += x * x
    return s, q, n


# ------------------------------------------------------------------------------------------------------------------
# remapping
def bilinear_weights(slon, slat):
    """Bilinear weights from a regular lon-lat grid (cyclic in lon) to r180x91."""
    slon = np.asarray(slon, float) % 360.0
    o = np.argsort(slon)
    slon = slon[o]
    lonx = np.concatenate([slon[-1:] - 360.0, slon, slon[:1] + 360.0])
    ix = np.searchsorted(lonx, TLON, side="right") - 1
    wx = (TLON - lonx[ix]) / (lonx[ix + 1] - lonx[ix])
    ilo = o[(ix - 1) % len(slon)]
    ihi = o[ix % len(slon)]
    slat = np.asarray(slat, float)
    asc = slat[0] < slat[-1]
    lat_s = slat if asc else slat[::-1]
    jy = np.clip(np.searchsorted(lat_s, TLAT, side="right") - 1, 0, len(lat_s) - 2)
    wy = np.clip((TLAT - lat_s[jy]) / (lat_s[jy + 1] - lat_s[jy]), 0.0, 1.0)   # poles: nearest source row
    jlo, jhi = (jy, jy + 1) if asc else (len(slat) - 1 - jy, len(slat) - 2 - jy)
    # cdo quirk kept: target rows beyond the source latitudes (the poles, |lat| = 90) get one value for the whole row,
    # the one of the first longitude (cdo searches in 3-D, where all pole points are the same point).
    outside = (TLAT < lat_s[0]) | (TLAT > lat_s[-1])
    return ilo, ihi, wx, jlo, jhi, wy, outside


def bilinear_apply(f, W):
    ilo, ihi, wx, jlo, jhi, wy, outside = W
    WX = wx[None, :]
    WY = wy[:, None]
    f00 = f[jlo][:, ilo]
    f01 = f[jlo][:, ihi]
    f10 = f[jhi][:, ilo]
    f11 = f[jhi][:, ihi]
    out = (1 - WY) * ((1 - WX) * f00 + WX * f01) + WY * ((1 - WX) * f10 + WX * f11)
    out[outside, :] = out[outside, :1]
    return out


def _clip(px, py, keep):
    """Sutherland-Hodgman clip of many polygons (rows of px, py) against one half-plane, vectorised.
    keep(x, y) -> (inside bool, intersection function)."""
    nx, ny = np.roll(px, -1, axis=1), np.roll(py, -1, axis=1)
    inside, cut = keep(px, py), keep(nx, ny)
    ins_c, ins_n = inside[0], cut[0]
    ix, iy = inside[1](px, py, nx, ny)
    # for each edge (cur -> next): emit cur if inside; emit intersection if the edge crosses the line
    ox = np.stack([px, ix], axis=2).reshape(px.shape[0], -1)
    oy = np.stack([py, iy], axis=2).reshape(px.shape[0], -1)
    ok = np.stack([ins_c, ins_c != ins_n], axis=2).reshape(px.shape[0], -1)
    order = np.argsort(~ok, axis=1, kind="stable")
    ox = np.take_along_axis(ox, order, 1)
    oy = np.take_along_axis(oy, order, 1)
    ok = np.take_along_axis(ok, order, 1)
    m = max(int(ok.sum(1).max()), 1)
    ox, oy, ok = ox[:, :m], oy[:, :m], ok[:, :m]
    # pad invalid slots with the first point (zero-length edges, area unchanged)
    ox = np.where(ok, ox, ox[:, :1])
    oy = np.where(ok, oy, oy[:, :1])
    return ox, oy, ok.any(1)


def conservative_weights(gridfile, chunk=400000):
    """Sparse matrix A (ntarget, nnode) of intersection areas (in the lon-deg x sin(lat) plane)."""
    with nc.Dataset(gridfile) as g:
        blon = np.asarray(g["lon_bnds"][:], float)
        blat = np.asarray(g["lat_bnds"][:], float)
    nnode, nv = blon.shape
    # unwrap longitudes around the first vertex
    blon = blon[:, :1] + ((blon - blon[:, :1] + 180.0) % 360.0 - 180.0)
    # polygons around a pole: the unwrapped ring does not close; close it along the pole
    wind = np.diff(np.concatenate([blon, blon[:, :1]], 1), axis=1)
    wind = ((wind + 180.0) % 360.0 - 180.0).sum(1)
    polar = np.abs(wind) > 180.0
    if polar.any():
        log(f"conservative: {polar.sum()} polygon(s) around a pole")
        pl = []
        for p in np.where(polar)[0]:
            x = np.unwrap(np.deg2rad(blon[p])) * 180 / np.pi
            y = blat[p]
            pole = 90.0 if y.mean() > 0 else -90.0
            xe = x[0] + np.sign(wind[p]) * 360.0                  # first vertex again, one turn further
            xs = np.concatenate([x, [xe, xe, x[0]]])
            ys = np.concatenate([y, [y[0], pole, pole]])
            pl.append((xs, ys))
        mv = max(len(a) for a, _ in pl)
        blon = np.concatenate([blon, np.repeat(blon[:, -1:], mv - nv, 1)], 1) if mv > nv else blon
        blat = np.concatenate([blat, np.repeat(blat[:, -1:], mv - nv, 1)], 1) if mv > nv else blat
        for p, (xs, ys) in zip(np.where(polar)[0], pl):
            blon[p, :len(xs)] = xs
            blon[p, len(xs):] = xs[-1]
            blat[p, :len(ys)] = ys
            blat[p, len(ys):] = ys[-1]
    sy = np.sin(np.deg2rad(blat))
    # target cell bounds
    lonb = np.arange(-1.0, 360.0, 2.0)                               # cell i: [lonb[i], lonb[i+1]] around 2*i
    latb = np.clip(np.concatenate([[-90.0], TLAT[:-1] + 1.0, [90.0]]), -90, 90)
    syb = np.sin(np.deg2rad(latb))
    rows, cols, vals = [], [], []
    for c0 in range(0, nnode, chunk):
        X = blon[c0:c0 + chunk]
        Y = sy[c0:c0 + chunk]
        node = np.arange(c0, c0 + X.shape[0])
        i0 = np.floor((X.min(1) + 1.0) / 2.0).astype(int)
        i1 = np.floor((X.max(1) + 1.0) / 2.0).astype(int)
        j0 = np.clip(np.searchsorted(syb, Y.min(1), side="right") - 1, 0, len(TLAT) - 1)
        j1 = np.clip(np.searchsorted(syb, Y.max(1), side="right") - 1, 0, len(TLAT) - 1)
        ni, nj = i1 - i0 + 1, j1 - j0 + 1
        npair = ni * nj
        p = np.repeat(np.arange(X.shape[0]), npair)
        k = np.arange(npair.sum()) - np.repeat(np.cumsum(npair) - npair, npair)
        ii = i0[p] + k % ni[p]
        jj = j0[p] + k // ni[p]
        px, py = X[p], Y[p]
        alive = np.ones(len(p), bool)
        x_lo = lonb[0] + 2.0 * ii
        x_hi = x_lo + 2.0
        y_lo, y_hi = syb[jj], syb[jj + 1]
        # clip against the four sides (per-pair bounds)
        for axis, bound, greater in ((0, x_lo, True), (0, x_hi, False), (1, y_lo, True), (1, y_hi, False)):
            def keep(x, y, axis=axis, bound=bound, greater=greater):
                c = x if axis == 0 else y
                b = bound[:, None]
                ins = c >= b if greater else c <= b

                def inter(x0, y0, x1, y1):
                    if axis == 0:
                        t = np.divide(b - x0, x1 - x0, out=np.zeros_like(x0), where=(x1 != x0))
                        return np.broadcast_to(b, x0.shape).copy(), y0 + t * (y1 - y0)
                    t = np.divide(b - y0, y1 - y0, out=np.zeros_like(y0), where=(y1 != y0))
                    return x0 + t * (x1 - x0), np.broadcast_to(b, y0.shape).copy()
                return ins, inter
            px, py, ok = _clip(px, py, keep)
            alive &= ok
        area = 0.5 * np.abs((px * np.roll(py, -1, 1) - np.roll(px, -1, 1) * py).sum(1))
        good = alive & (area > 0)
        rows.append((jj[good] * len(TLON) + ii[good] % len(TLON)))
        cols.append(node[p[good]])
        vals.append(area[good])
        log(f"conservative weights: {min(c0 + chunk, nnode)}/{nnode} nodes")
    A = sparse.csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))),
                          shape=(len(TLAT) * len(TLON), nnode))
    A.sum_duplicates()
    return A


def conservative_apply(A, field, valid):
    """field, valid: (nnode,) -> (nlat, nlon) float64 with NaN where no valid source."""
    num = A @ np.where(valid, field, 0.0)
    den = A @ valid.astype(np.float64)
    out = np.full(num.shape, np.nan)
    np.divide(num, den, out=out, where=den > 0)
    return out.reshape(len(TLAT), len(TLON))


# ------------------------------------------------------------------------------------------------------------------
# output
def copy_attrs(src, dst, skip=("_FillValue", "missing_value", "coordinates")):
    for a in src.ncattrs():
        if a not in skip:
            dst.setncattr(a, src.getncattr(a))


def write_out(path, name, data, fill, src_path, src_var, tdim, tunits, tval, level=None, time_bnds=None):
    """Write one seasonal file in the layout of the .sh output. data: (nlat, nlon), NaN = missing."""
    with nc.Dataset(src_path) as s, nc.Dataset(path, "w", format="NETCDF4") as d:
        d.createDimension(tdim, None)
        if time_bnds is not None:
            d.createDimension("bnds", 2)
        d.createDimension("lon", len(TLON))
        d.createDimension("lat", len(TLAT))
        if level is not None:
            d.createDimension(level[0], 1)
        t = d.createVariable(tdim, "f8", (tdim,))
        t.setncatts({"standard_name": "time", "long_name": "Time axis", "units": tunits, "calendar": "gregorian",
                     "axis": "T"})
        if time_bnds is not None:
            t.bounds = "time_bnds"
            tb = d.createVariable("time_bnds", "f8", (tdim, "bnds"))
            tb[0, :] = time_bnds
        t[0] = tval
        lo = d.createVariable("lon", "f8", ("lon",))
        lo.setncatts({"standard_name": "longitude", "long_name": "longitude", "units": "degrees_east", "axis": "X"})
        lo[:] = TLON
        la = d.createVariable("lat", "f8", ("lat",))
        la.setncatts({"standard_name": "latitude", "long_name": "latitude", "units": "degrees_north", "axis": "Y"})
        la[:] = TLAT
        if level is not None:
            lname, lval, lsrc = level
            lv = d.createVariable(lname, "f4", (lname,))
            if lsrc is not None and lsrc in s.variables:
                copy_attrs(s[lsrc], lv, skip=("_FillValue", "missing_value", "bounds"))
            lv[:] = lval
        if level is None:
            dims = (tdim, "lat", "lon")
        elif level[0] == "nz":
            dims = (tdim, "lat", "lon", "nz")                 # cdo keeps FESOM's level-last order
        else:
            dims = (tdim, level[0], "lat", "lon")
        v = d.createVariable(name, "f4", dims, fill_value=np.float32(fill))
        copy_attrs(s[src_var], v)
        v.missing_value = np.float32(fill)
        x = np.where(np.isfinite(data), data, fill).astype(np.float32)
        if level is None:
            v[0] = x
        elif level[0] == "nz":
            v[0, :, :, 0] = x
        else:
            v[0, 0] = x
        for a in ("name", "description", "title", "timeStamp", "uuid"):
            if a in s.ncattrs():
                d.setncattr(a, s.getncattr(a))
        d.history = "preprocess_AWI-CM3-XIOS.py (in-memory replacement of preprocess_AWI-CM3-XIOS.sh)"


def last_time(paths, tname, seas_index):
    """Time (in the units of the first file) of the last time step of a season, as cdo yseasmean writes it."""
    with nc.Dataset(paths[0]) as d:
        units, cal = d[tname].units, getattr(d[tname], "calendar", "standard")
    best = None
    for p in paths[::-1]:
        with nc.Dataset(p) as d:
            tv = d[tname]
            dates = cftime.num2date(tv[:], tv.units, getattr(tv, "calendar", "standard"))
            sel = [x for x in dates if MONTH2SEAS[x.month] == seas_index]
            if sel:
                best = sel[-1]
                break
    return units, float(cftime.date2num(best, units, cal))


# ------------------------------------------------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("origdir"); ap.add_argument("outdir"); ap.add_argument("model_name")
    ap.add_argument("starty", type=int); ap.add_argument("endy", type=int); ap.add_argument("gridfile")
    ap.add_argument("deltmp", nargs="?", default="true")
    ap.add_argument("fluxscale", nargs="?", type=float, default=1.0)
    ap.add_argument("--nproc", type=int, default=int(os.environ.get("CMPI_JOBS", 8)))
    ap.add_argument("--only", default="", help="comma list of groups to run: atm,oce3d,oce2d (default all)")
    ap.add_argument("--pl-freq", default="1m", choices=["1m", "6h"],
                    help="frequency of the pressure-level files for u and z: 1m (preprocess_AWI-CM3-XIOS.sh) or 6h "
                         "(preprocess_AWI-CM3-XIOS_6h.sh: atm_remapped_6h_pl_<var>_6h_pl_YYYY-YYYY.nc; the seasonal "
                         "mean then runs over all 6-hourly steps, as yseasmean does)")
    a = ap.parse_args()
    os.makedirs(a.outdir, exist_ok=True)
    years = list(range(a.starty, a.endy + 1))
    groups = set(a.only.split(",")) if a.only else {"atm", "oce3d", "oce2d"}
    out = lambda var, lev, seas: os.path.join(a.outdir, f"{var}_{a.model_name}_{TAG}_{lev}_{seas}.nc")
    pool = Pool(a.nproc)
    t0 = _time.time()

    # ---------------------------------------------------------------- OpenIFS
    if "atm" in groups:
        atm = {"ci": None, "2t": None, "ttr": None, "tcc": None, "cp": None, "lsp": None, "10u": None, "10v": None,
               "u": 30000.0, "z": 50000.0}
        means, files = {}, {}
        for var, plev in atm.items():
            freq = "1m" if plev is None else f"{a.pl_freq}_pl"
            paths = [oifs_file(a.origdir, var, y, freq) for y in years]
            files[var] = paths
            s, n = 0.0, 0.0
            for ss, nn in pool.imap(acc_oifs, [(p, var, plev) for p in paths]):
                s = s + ss
                n = n + nn
            means[var] = s / n[:, None, None]
            log(f"OpenIFS {var}: {len(paths)} years, time steps per season {n.astype(int).tolist()}")
        with nc.Dataset(files["ci"][0]) as d:
            W = bilinear_weights(d["lon"][:], d["lat"][:])
        sc = a.fluxscale
        derived = {  # name: (expression on source-grid means, source var for attributes, level)
            "siconc": (lambda m: m["ci"] * 100.0, "ci", "surface"),
            "tas": (lambda m: m["2t"], "2t", "surface"),
            "clt": (lambda m: m["tcc"] * 100.0, "tcc", "surface"),
            "pr": (lambda m: m["lsp"] / (sc / 900.0) + m["cp"] / (sc / 900.0), "lsp", "surface"),
            "rlut": (lambda m: m["ttr"] / (sc * -1.0), "ttr", "surface"),
            "uas": (lambda m: m["10u"], "10u", "surface"),
            "vas": (lambda m: m["10v"], "10v", "surface"),
            "ua": (lambda m: m["u"], "u", "300hPa"),
            "zg": (lambda m: m["z"] / 9.807, "z", "500hPa"),
        }
        for name, (fun, src, lev) in derived.items():
            f = fun(means)
            for si, seas in enumerate(SEASONS):
                units, tval = last_time(files[src], "time_counter", si)
                level = None
                if lev != "surface":
                    level = ("pressure_levels", atm[src], "pressure_levels")
                write_out(out(name, lev, seas), name, bilinear_apply(f[si], W), 1e20, files[src][0], src,
                          "time_counter", units, tval, level=level)
        log(f"OpenIFS done ({_time.time() - t0:.0f} s)")

    A = None
    # ---------------------------------------------------------------- FESOM 2-D (MLD3 mean, ssh std)
    if "oce2d" in groups:
        A = conservative_weights(a.gridfile)
        log(f"conservative weights ready, nnz {A.nnz} ({_time.time() - t0:.0f} s)")
        for var, mode, name in (("MLD3", "mean", "mlotst"), ("ssh", "std", "zos")):
            paths = [f"{a.origdir}/fesom/{var}.fesom.{y}.nc" for y in years]
            s = q = n = 0
            for ss, qq, nn in pool.imap(acc_oce2d, [(p, var, mode) for p in paths]):
                s = s + ss
                n = n + nn
                if qq is not None:
                    q = q + qq
            for si, seas in enumerate(SEASONS):
                valid = n[si] > 0
                mean = np.divide(s[si], n[si], out=np.zeros_like(s[si]), where=valid)
                if mode == "mean":
                    field = -mean                                           # divc,-1
                    fill = 9.96921e36
                    units, tval = last_time(paths, "time", si)
                    tb = None
                else:
                    var_ = np.divide(q[si], n[si], out=np.zeros_like(s[si]), where=valid) - mean ** 2
                    field = np.sqrt(np.maximum(var_, 0.0))                  # timstd, divisor n
                    fill = 0.0
                    units, t_last = last_time(paths, "time", si)
                    with nc.Dataset(paths[0]) as d:
                        tv = d["time"]
                        first = [x for x in cftime.num2date(tv[:], tv.units, tv.calendar) if MONTH2SEAS[x.month] == si][0]
                        t_first = float(cftime.date2num(first, units, "gregorian"))
                    tb = [t_first, t_last]
                    tval = 0.5 * (t_first + t_last)
                g = conservative_apply(A, field, valid)
                write_out(out(name, "surface", seas), name, g, fill, paths[0], var, "time", units, tval, time_bnds=tb)
            log(f"FESOM {var}: {len(paths)} years, days per season {[int(n[i].max()) for i in range(4)]}")
        log(f"FESOM 2-D done ({_time.time() - t0:.0f} s)")

    # ---------------------------------------------------------------- FESOM 3-D (temp, salt)
    if "oce3d" in groups:
        if A is None:
            A = conservative_weights(a.gridfile)
        for var, name in (("temp", "thetao"), ("salt", "so")):
            paths = [f"{a.origdir}/fesom/{var}.fesom.{y}.nc" for y in years]
            with nc.Dataset(paths[0]) as d:
                z = np.asarray(d["nz"][:], float)
            idx = np.zeros((len(OCE_LEVELS), 2), int)
            w = np.zeros((len(OCE_LEVELS), 2))
            for L, lev in enumerate(OCE_LEVELS):
                k = int(np.clip(np.searchsorted(z, lev, side="right") - 1, 0, len(z) - 2))
                w2 = (lev - z[k]) / (z[k + 1] - z[k])
                idx[L] = (k, k + 1)
                w[L] = (1.0 - w2, w2)
            s = n = 0
            for ss, nn in pool.imap(acc_oce3d, [(p, var, idx, w) for p in paths]):
                s = s + ss
                n = n + nn
            for L, lev in enumerate(OCE_LEVELS):
                for si, seas in enumerate(SEASONS):
                    valid = n[si, :, L] > 0
                    mean = np.divide(s[si, :, L], n[si, :, L], out=np.zeros(valid.shape), where=valid)
                    units, tval = last_time(paths, "time", si)
                    g = conservative_apply(A, mean, valid)
                    write_out(out(name, f"{int(lev)}m", seas), name, g, 9.96921e36, paths[0], var, "time", units,
                              tval, level=("nz", lev, "nz"))
            log(f"FESOM {var}: {len(paths)} years, steps per season {[int(n[i].max()) for i in range(4)]}")
        log(f"FESOM 3-D done ({_time.time() - t0:.0f} s)")
    pool.close()
    log(f"finished in {_time.time() - t0:.0f} s")


if __name__ == "__main__":
    sys.exit(main())
