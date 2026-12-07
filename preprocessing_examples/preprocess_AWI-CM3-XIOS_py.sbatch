#!/bin/bash
#SBATCH --job-name=cmpi_prep_py
#SBATCH --partition=shared
#SBATCH --account=ab0246
#SBATCH --cpus-per-task=16
#SBATCH --mem=120G
#SBATCH --time=06:00:00
#SBATCH --output=%x_%j.log
# Run preprocess_AWI-CM3-XIOS.py (in-memory replacement of preprocess_AWI-CM3-XIOS.sh) and then cmpitool.
# Usage: sbatch preprocess_AWI-CM3-XIOS_py.sbatch ORIGDIR OUTDIR MODEL_NAME STARTY ENDY GRIDFILE [FLUXSCALE] [CMPI_OUT]
#   With CMPI_OUT, cmpitool (this repository, or $CMPITOOL) is run on OUTDIR afterwards.
#   PL_FREQ=6h selects the 6-hourly pressure-level input of preprocess_AWI-CM3-XIOS_6h.sh.
#   Submit from preprocessing_examples/ (or anywhere: the script falls back to the submit directory).
#   e.g. sbatch preprocess_AWI-CM3-XIOS_py.sbatch \
#          /work/bb1469/a270089/runtime/awiesm3-v3.4.2/AWI-ESM3-VEG-HR-CMIP7-historical_1949/outdata \
#          /path/to/cmpitool/input AWI-ESM3-veg-HR 1989 2014 \
#          /work/ab0246/a270092/input/fesom2/dars2/mesh.nc 3600 /path/to/cmpitool/output
set -e
# Python with netCDF4, numpy, scipy, cftime (and xarray, geopandas for cmpitool): conda env $CMPI_CONDA_ENV
# (default reval) via $HOME/loadconda.sh if present, else the python on PATH.
if [ -f $HOME/loadconda.sh ]; then source $HOME/loadconda.sh; conda activate ${CMPI_CONDA_ENV:-reval}; fi
export HDF5_USE_FILE_LOCKING=FALSE
HERE=$(cd "$(dirname "$0")" 2>/dev/null && pwd)
[ -f "$HERE/preprocess_AWI-CM3-XIOS.py" ] || HERE=$SLURM_SUBMIT_DIR
ORIG=$1; OUT=$2; NAME=$3; Y0=$4; Y1=$5; GRID=$6; FS=${7:-1}; CMPIOUT=$8
/usr/bin/time -v python -u $HERE/preprocess_AWI-CM3-XIOS.py $ORIG $OUT $NAME $Y0 $Y1 $GRID true $FS --nproc 8 --pl-freq ${PL_FREQ:-1m}
if [ -n "$CMPIOUT" ]; then
  TOOL=${CMPITOOL:-$HERE/..}
  python -u - "$OUT" "$CMPIOUT" "$NAME" "$TOOL" <<'EOF'
import os, sys
TOOL = os.path.abspath(sys.argv[4])
sys.path.insert(0, TOOL)
from cmpitool import cmpitool, cmpisetup
IN, OUT, NAME = sys.argv[1:4]
variable, region, climate_model, siconc, tas, clt, pr, rlut, uas, vas, ua, zg, zos, mlotst, thetao, so = cmpisetup()
models = [climate_model(name=NAME, variables=[siconc, tas, clt, pr, rlut, uas, vas, ua, zg, zos, mlotst, thetao, so])]
for sub in ["abs", "frac", "plot", "plot/maps"]:
    os.makedirs(os.path.join(OUT, sub), exist_ok=True)
cmpitool(IN.rstrip("/") + "/", models, verbose=False, biasmaps=False, obs_path=os.path.join(TOOL, "obs"),
         eval_path=os.path.join(TOOL, "eval", "ERA5"), out_path=OUT.rstrip("/") + "/", use_for_eval=False)
EOF
  tail -1 $CMPIOUT/frac/${NAME}_fraction.csv
fi
