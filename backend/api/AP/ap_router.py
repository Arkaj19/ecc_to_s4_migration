from fastapi import APIRouter, UploadFile, File, Form, HTTPException
from fastapi.responses import StreamingResponse, FileResponse
import io, os

from backend.config import REPORTS_DIR, TEMPLATES_DIR
from backend.api.AP.ap_processor import (
    process_ap_registry,
    RegistryMismatchError as APMismatchError,
    CurrencyReviewRequiredError as APCurrencyReviewRequiredError,
)
from backend.api.AP.ap_validator import validate_ap_files
from backend.report_generator import generate_ap_validation_report

router = APIRouter(tags=["Accounts Payable"])  # no prefix — keeps your existing URLs unchanged

AP_TEMPLATE_PATH = os.path.join(TEMPLATES_DIR, "AP Data Load Sheet - SIT2.xlsx")
AP_CURRENCY_DUMP_PATH = os.path.join(REPORTS_DIR, "AP_Currency_Mismatch_Deleted.xlsx")
AP_REPORT_PATH = os.path.join(REPORTS_DIR, "AP_Validation_Report.pdf")


@router.post("/process-ap")
async def process_ap(file: UploadFile = File(...), currency_action: str = Form(None)):
    if not file.filename.lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="Only Excel files (.xlsx, .xls) are accepted.")
    try:
        file_bytes = await file.read()
        reg_io = io.BytesIO(file_bytes)
        out_buf, validation_errors = process_ap_registry(
            reg_io, template_path=AP_TEMPLATE_PATH, currency_action=currency_action,
        )
        currency_review = getattr(out_buf, "currency_review", None)
        response_headers = {
            "Content-Disposition": "attachment; filename=AP_Data_Load_SIT2_filled.xlsx",
            "X-Validation-Error-Count": str(len(validation_errors)),
        }
        if currency_review:
            dump_buffer = currency_review.get("dump_buffer")
            if dump_buffer is not None:
                with open(AP_CURRENCY_DUMP_PATH, "wb") as dump_file:
                    dump_file.write(dump_buffer.getvalue())
            response_headers.update({
                "X-Currency-Review-Status": currency_review["status"],
                "X-Currency-Action": str(currency_review["action"] or ""),
                "X-Currency-Mismatch-Count": str(currency_review["mismatch_count"]),
                "X-Currency-Dump-Rows": str(currency_review["dump_rows"]),
                "X-Currency-Retained-Rows": str(currency_review["retained_rows"]),
                "X-Currency-Dump-Available": str(currency_review.get("dump_buffer") is not None),
            })
        response_headers["Access-Control-Expose-Headers"] = ", ".join(response_headers.keys())
        return StreamingResponse(out_buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers=response_headers)
    except APCurrencyReviewRequiredError as e:
        return e.review_payload
    except APMismatchError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        import traceback; traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Error processing AP registry: {str(e)}")


@router.get("/download-ap-currency-dump")
async def download_ap_currency_dump():
    if not os.path.exists(AP_CURRENCY_DUMP_PATH):
        raise HTTPException(status_code=404, detail="No deleted-records file is available yet. Run /process-ap with currency_action=\"DELETE\" first.")
    return FileResponse(path=AP_CURRENCY_DUMP_PATH, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename="AP_Currency_Mismatch_Deleted.xlsx")


@router.get("/download-ap-report")
async def download_ap_report():
    if not os.path.exists(AP_REPORT_PATH):
        raise HTTPException(status_code=404, detail="AP validation report has not been generated yet.")
    return FileResponse(path=AP_REPORT_PATH, media_type="application/pdf", filename="AP_Validation_Report.pdf")


@router.post("/validate-ap-reconciliation")
async def validate_ap_reconciliation(registry_file: UploadFile = File(...), filled_file: UploadFile = File(...)):
    if not registry_file.filename.lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="ECC registry must be an Excel file (.xlsx or .xls).")
    if not filled_file.filename.lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="S/4 filled file must be an Excel file (.xlsx or .xls).")
    try:
        registry_io = io.BytesIO(await registry_file.read())
        filled_io = io.BytesIO(await filled_file.read())
        result = validate_ap_files(registry_file=registry_io, filled_file=filled_io)
        generate_ap_validation_report(validation_payload=result, output_path=AP_REPORT_PATH, source_file_name=registry_file.filename, target_file_name=filled_file.filename)
        result["report_available"] = True
        result["report_file"] = "AP_Validation_Report.pdf"
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        import traceback; traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Error validating AP files: {str(e)}")