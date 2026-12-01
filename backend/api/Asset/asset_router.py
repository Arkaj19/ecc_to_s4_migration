from fastapi import APIRouter, UploadFile, File, Form, HTTPException
from fastapi.responses import StreamingResponse, FileResponse
import json
import io
import os

from backend.config import REPORTS_DIR, TEMPLATES_DIR
from backend.api.Asset.asset_processor import (
    process_asset_registry,
    RegistryMismatchError as AssetMismatchError,
)

router = APIRouter(tags=["Asset"])

TEMPLATE_PATH = os.path.join(TEMPLATES_DIR, "assets_load_template.xlsx")
NEW_FY_TEMPLATE_PATH = os.path.join(TEMPLATES_DIR, "assets_new_fy_template.xlsx")
ASSET_NEW_FY_PATH = os.path.join(REPORTS_DIR, "Assets_New_FY_Load_filled.xlsx")


def _parse_custom_mappings(mappings_json: str):
    """
    Shared by /process-asset and /validate-asset so both endpoints apply
    the exact same custom mapping overrides.
    """
    if not mappings_json:
        return None
    try:
        parsed = json.loads(mappings_json)
        custom_maps = {}

        if 'cocd' in parsed:
            custom_maps['cocd'] = {
                item['ecc_cocd']: item['s4_cocd']
                for item in parsed['cocd']
                if 'ecc_cocd' in item and 's4_cocd' in item
            }

        if 'plant_loc' in parsed:
            custom_maps['plant_loc'] = {}
            for item in parsed['plant_loc']:
                if all(k in item for k in ('ecc_plant', 'ecc_location', 's4_plant', 's4_location')):
                    try:
                        p_key = int(float(item['ecc_plant']))
                    except (ValueError, TypeError):
                        p_key = str(item['ecc_plant']).strip()
                    l_key = str(item['ecc_location']).strip().upper()
                    custom_maps['plant_loc'][(p_key, l_key)] = {
                        "s4_plant": item['s4_plant'],
                        "s4_location": item['s4_location']
                    }

        if 'cost_center' in parsed:
            custom_maps['cost_center'] = {}
            for item in parsed['cost_center']:
                if 'ecc_cost_center' in item and 's4_cost_center' in item:
                    try:
                        cc_key = int(float(item['ecc_cost_center']))
                    except (ValueError, TypeError):
                        cc_key = str(item['ecc_cost_center']).strip()
                    custom_maps['cost_center'][cc_key] = item['s4_cost_center']

        return custom_maps
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to parse custom mappings JSON: {str(e)}")


@router.post("/process-asset")
async def process_asset(
    file: UploadFile = File(...),
    mappings_json: str = Form(None)
):
    """
    POST endpoint that intakes the Registry excel file and returns the
    populated S/4 HANA assets_load_template file.
    """
    if not file.filename.lower().endswith(('.xlsx', '.xls')):
        raise HTTPException(status_code=400, detail="Only Excel files (.xlsx, .xls) are accepted.")

    custom_maps = _parse_custom_mappings(mappings_json)

    try:
        file_bytes = await file.read()
        reg_io = io.BytesIO(file_bytes)

        out_buf, validation_errors = process_asset_registry(
            reg_io,
            template_path=TEMPLATE_PATH,
            custom_mappings=custom_maps,
            sheet_names=['US01', 'US06', 'CA01'],
            new_fy_template_path=NEW_FY_TEMPLATE_PATH,
        )

        # The new-FY workbook is kept on disk for /download-asset-new-fy;
        # remove any file left by a previous run so it can't be served stale.
        new_fy = out_buf.new_fy
        if new_fy['buffer'] is not None:
            with open(ASSET_NEW_FY_PATH, "wb") as new_fy_file:
                new_fy_file.write(new_fy['buffer'].getvalue())
        elif os.path.exists(ASSET_NEW_FY_PATH):
            os.remove(ASSET_NEW_FY_PATH)

        return StreamingResponse(
            out_buf,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f"attachment; filename=assets_load_template_filled.xlsx",
                "X-Validation-Error-Count": str(len(validation_errors)),
                "X-New-FY-Rows": str(new_fy['rows']),
                "X-Dropped-Rows": str(new_fy['dropped']),
                "Access-Control-Expose-Headers": "X-Validation-Error-Count, X-New-FY-Rows, X-Dropped-Rows",
            }
        )
    except AssetMismatchError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Error processing asset registry: {str(e)}")


@router.get("/download-asset-new-fy")
async def download_asset_new_fy():
    """
    Downloads the separate new-FY asset load file from the last
    /process-asset run: company code 1000 assets whose ODep.Start is on
    or after 1 June 2026, built from the new-FY template.
    """
    if not os.path.exists(ASSET_NEW_FY_PATH):
        raise HTTPException(
            status_code=404,
            detail=(
                "No new-FY asset file is available. Run /process-asset "
                "with a registry that has qualifying assets first."
            ),
        )

    return FileResponse(
        path=ASSET_NEW_FY_PATH,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="Assets_New_FY_Load_filled.xlsx",
    )


@router.post("/validate-asset")
async def validate_asset(
    file: UploadFile = File(...),
    mappings_json: str = Form(None),
    sheet_names: str = Form("US01,US06,CA01")
):
    if not file.filename.lower().endswith(('.xlsx', '.xls')):
        raise HTTPException(status_code=400, detail="Only Excel files (.xlsx, .xls) are accepted.")

    custom_maps = _parse_custom_mappings(mappings_json)
    sheet_list = [s.strip() for s in sheet_names.split(",") if s.strip()]

    try:
        file_bytes = await file.read()
        reg_io = io.BytesIO(file_bytes)

        _out_buf, validation_errors = process_asset_registry(
            reg_io,
            template_path=TEMPLATE_PATH,
            custom_mappings=custom_maps,
            sheet_names=sheet_list,
            new_fy_template_path=NEW_FY_TEMPLATE_PATH,
        )

        counts = {}
        for err in validation_errors:
            sheet = err['sheet']
            if err.get('workbook') == 'new_fy':
                sheet = f"New FY - {sheet}"
            key = (sheet, err['field_label'])
            counts[key] = counts.get(key, 0) + 1

        errors = [
            {
                "sheet": sheet,
                "column": column,
                "missing_rows": count,
                "message": (
                    f"Mandatory column {column} of sheet {sheet} has "
                    f"{count} missing row{'s' if count != 1 else ''}."
                ),
            }
            for (sheet, column), count in counts.items()
        ]

        return {"valid": len(errors) == 0, "errors": errors}

    except AssetMismatchError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Error validating asset registry: {str(e)}")