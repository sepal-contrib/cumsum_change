import os
os.environ['TF_CPP_MIN_LOG_LEVEL'] = '3'  # 3 means ERROR and higher messages are logged
import time
from datetime import timedelta
from pathlib import Path
import concurrent.futures

from osgeo import gdal
import pandas as pd
import numpy as np
import rasterio as rio

import tensorflow as tf
import tensorflow_probability as tfp

from component import parameter as cp
from component.message import cm


def cumsum(residuals, threshold=None):

    # do cumsum calculation
    cumsum = tf.math.cumsum(residuals, axis=0)
    s_max = tf.math.reduce_max(cumsum, axis=0)
    s_min = tf.math.reduce_min(cumsum, axis=0)
    s_diff = tf.subtract(s_max, s_min)

    # get podition of max value
    argmax = tf.math.argmax(cumsum, axis=0)

    # filter out based on expected change
    if threshold:

        # we might have all zeros within s_diff tile. the bollenamask is empty and throws an error
        # therefore we simply set the full output to zeros in that case
        try:
            n = tf.cast(
                tfp.stats.percentile(
                    tf.boolean_mask(s_diff, tf.math.not_equal(s_diff, 0)), 95
                ),
                "float32",
            )
            argmax = tf.where(tf.greater(n, s_diff), tf.zeros_like(argmax), argmax)
            s_diff = tf.where(tf.greater(n, s_diff), tf.zeros_like(s_diff), s_diff)
        except:
            argmax = tf.zeros_like(argmax)
            s_diff = tf.zeros_like(s_diff)

    return s_diff, argmax


def bootstrap(stack, s_diff, nr_bootstraps):

    # intialize iteration variables
    i, comparison_array, change_sum = 0, tf.zeros(s_diff.shape), tf.zeros(s_diff.shape)
    while i < nr_bootstraps:

        # shuffle first axis
        shuffled_index = tf.random.shuffle(range(stack.shape[0]))

        # run cumsum on re-shuffled stack
        s_diff_bs, _ = cumsum(tf.gather(stack, shuffled_index, axis=0))

        # compare if s_diff_bs is greater and sum up
        comparison_array += tf.cast(tf.greater(s_diff, s_diff_bs), "float32")

        # sum up random change magnitude s_diff_bs
        change_sum += s_diff_bs

        # set counter
        i += 1

    # calculate final confidence and significance
    confidences = tf.math.divide_no_nan(comparison_array, nr_bootstraps)
    signficance = tf.math.subtract(
        1,
        tf.math.divide_no_nan(tf.math.divide_no_nan(change_sum, nr_bootstraps), s_diff),
    )

    # calculate final confidence level
    change_point_confidence = tf.math.multiply(confidences, signficance)

    return change_point_confidence


def main(args_list):

    infile, outfile, params = args_list
    (
        nr_bootstraps,
        date_index_subset,
        dates_float,
        threshold_area,
        threshold_change,
    ) = params.values()

    with rio.open(infile) as src:

        # get dates from descriptions
        dates = list(src.descriptions)

        # sort them ascedning
        dates_sorted = sorted(dates)

        # get band number index
        idx = [dates.index(date) for date in dates_sorted]

        # SEPAL stacks without their own no-data value use 0
        nodata = 0 if src.nodata is None else src.nodata

        # update metadata, 0 is "no change" in the output
        outmeta = src.meta
        outmeta.update(count=3, driver="GTiff", dtype="float32", nodata=0)
        outmeta.update(blockxsize=256, blockysize=256, tiled=True)

        with rio.open(outfile, "w", **outmeta) as dst:

            for ij, window in dst.block_windows():

                # read array and subset it by start and enddate
                stack = src.read(window=window)[idx][date_index_subset]

                # leave the missing pixels out of the mean
                valid = np.isfinite(stack) & (stack != nodata)
                stack_tf = tf.convert_to_tensor(
                    np.where(valid, stack, 0).astype("float32")
                )
                mask = tf.convert_to_tensor(valid.astype("float32"))

                # calculate mean
                mean_tf = tf.math.divide_no_nan(
                    tf.math.reduce_sum(stack_tf, axis=0),
                    tf.math.reduce_sum(mask, axis=0),
                )

                # calculate residuals (broadcasting here)
                residuals = tf.math.subtract(stack_tf, mean_tf)

                # missing pixels don't add to the cumulative sum
                residuals = tf.where(valid, residuals, tf.zeros_like(stack_tf))

                # get original cumsum caluclation and dates
                s_diff, argmax = cumsum(residuals, threshold_area)

                # get dates into change array
                change = np.array(dates_float)[argmax.numpy()]
                s_diff = s_diff.numpy()
                # get s_diff into shape of residuals and mask residuals by it
                # residuals_masked = tf.broadcast_to(tf.math.divide_no_nan(s_diff, s_diff), residuals.shape) * residuals

                # get confidence from bootstrap procedure
                confidences = bootstrap(residuals, s_diff, nr_bootstraps).numpy()
                confidences[confidences < threshold_change] = 0
                confidences[s_diff == 0] = 0
                # set change pixels with 0 confidence to 0
                change[confidences < threshold_change] = 0
                s_diff[confidences < threshold_change] = 0
                change[s_diff == 0] = 0

                # write to output
                out_stack = np.stack((change, confidences, s_diff)).astype(np.float32)
                dst.write(out_stack, window=window)


def run_cumsum(
    ts_folder,
    outdir,
    tiles,
    period,
    bstraps,
    area_thld,
    conf_thld,
    out,
    alert_module=False,
):

    out.add_live_msg("Preparing processing")

    # create output folder and file
    outdir = cp.result_dir / outdir
    outdir.mkdir(exist_ok=True, parents=True)

    start = str(period[0])[:10]
    end = str((period[-1] + timedelta(days=32)).replace(day=1) - timedelta(days=1))[:10]

    # build the name of the output file
    str_conf_thld = str(conf_thld).replace(".", "-")
    name = f"cumsum_results_{start}_{end}_{bstraps}_{area_thld}_{str_conf_thld}"
    result_file = outdir / f"{name}.tif"

    # create list of args for parallel processing
    args_list, outfiles = [], []
    for tile in tiles:

        # get the dates files
        dates_file = list(ts_folder.glob(f"{tile}/dates.csv"))[0]

        # get the tiles
        sub_stack_files = list(ts_folder.glob(f"{tile}/tile*/stack.vrt"))

        with open(dates_file) as f:
            dates = f.readlines()

        # create time index and subset
        date_index = pd.DatetimeIndex(dates)
        date_index_subset = np.where(
            (date_index > period[0]) & (date_index < period[1])
        )

        # create float representation of dates for output array
        dates = date_index[date_index_subset]
        dates_float = [date.year + np.round(date.dayofyear / 365, 3) for date in dates]

        # create
        params = {
            "nr_bootstraps": bstraps,
            "date_index_subset": date_index_subset,
            "dates_float": dates_float,
            "threshold_area": area_thld,
            "threshold_change_confidence": conf_thld,
        }

        # fill in lists for processing
        for sub_stack in sub_stack_files:
            outname = Path(sub_stack).parent.stem
            outfile = outdir.joinpath(f"{tile}_{outname}.tiff")
            args_list.append([sub_stack, outfile, params])
            outfiles.append(str(outfile))

    out.add_live_msg("Processing in parallel.")
    # parallel execution
    with concurrent.futures.ThreadPoolExecutor(max_workers=os.cpu_count()) as executor:
        executor.map(main, args_list)

    out.add_live_msg("Merging tiles to final result file.")
    # merge tiles as vrt
    tmpvrt = outdir.joinpath("merged_tiles.vrt")
    opts = gdal.BuildVRTOptions(srcNodata=0, VRTNodata=0)
    vrt = gdal.BuildVRT(str(tmpvrt), outfiles, options=opts)
    vrt.FlushCache()

    # merge tiles as vrt
    # tmpvrt = outdir.joinpath('merged_tiles.vrt')
    # cmd = f'gdalbuildvrt -srcnodata 0 {str(tmpvrt)} {" ".join(outfiles)}'
    # os.system(cmd)

    # and translate to a single geotiff
    with rio.open(tmpvrt) as src:

        meta = src.meta
        meta.update(driver="GTiff")

        with rio.open(result_file, "w", **meta) as dst:
            dst.write(src.read())
            # add band tags and descriptions
            dst.update_tags(1, "Change date")
            dst.set_band_description(1, "Change Date")
            dst.update_tags(2, "Confidence")
            dst.set_band_description(2, "Confidence")
            dst.update_tags(3, "Magnitude")
            dst.set_band_description(3, "Magnitude")

    # remove temporary files
    tmpvrt.unlink()
    for file in outfiles:
        Path(file).unlink()

    # export to alert module
    if alert_module:
        # we need a shapefile without dots for EE upload in alerts module
        result_shp = result_file.parent.joinpath(
            result_file.stem.replace(".", "_") + "_alert_aoi.shp"
        )
        prepare_for_alert_module(
            result_file,
            result_file.with_suffix(".alert_date.tif"),
            result_file.with_suffix(".alert_mask.tif"),
            result_shp,
        )


def prepare_for_alert_module(cusum_change_file, out_date, out_mask, out_aoi):

    import rasterio as rio
    import numpy as np
    from shapely.geometry import box, mapping
    import fiona

    with rio.open(cusum_change_file) as src:
        meta = src.meta
        arr = src.read(1)
        bounds = src.bounds
        crs = src.crs.to_dict()

    # create a datetime array that is year 1
    year2000array = np.array(
        (np.ones(arr.shape).ravel()).astype("int32").astype("str"),
        dtype="datetime64[D]",
    )

    # create a datetime array with the YEAR of change
    yearChangeArray = np.array(
        np.floor(arr.ravel()).astype("int32").astype("str"), dtype="datetime64[D]"
    )

    # create an array with the doy
    add_change_days = np.round((arr.ravel() - np.floor(arr.ravel())) * 365).astype(
        "int32"
    )

    # create timedelta
    timedelta_days = (
        (yearChangeArray - year2000array).astype("int32") - add_change_days
    ).reshape(arr.shape)

    # reset 0s to 0s
    timedelta_days[arr == 0] = 0
    mask = np.nan_to_num(timedelta_days / timedelta_days).astype("uint8")

    meta.update(count=1, tiled=True)
    with rio.open(out_date, "w", **meta) as dst:
        dst.write(timedelta_days.astype("float32"), 1)

    meta.update(dtype="uint8")
    with rio.open(out_mask, "w", **meta) as dst:
        dst.write(mask, 1)

    # AOI
    # create a Polygon from the raster bounds
    bbox = box(*bounds)
    # create a schema with no properties
    schema = {"geometry": "Polygon", "properties": {}}

    # create shapefile
    with fiona.open(out_aoi, "w", driver="ESRI Shapefile", crs=crs, schema=schema) as c:
        c.write({"geometry": mapping(bbox), "properties": {}})


def write_logs(log_file, start, end):

    with log_file.open("w") as f:
        f.write("Computation finished!\n")
        f.write("\n")
        f.write(f"Computation started on: {start} \n")
        f.write(f"Computation finished on: {end}\n")
        f.write("\n")
        f.write(f"Elapsed time: {end-start}")

    return
