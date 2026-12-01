from fastapi import APIRouter, UploadFile, File, Form, HTTPException
from fastapi.responses import StreamingResponse, FileResponse
import io
import os

from backend.config import REPORTS_DIR, TEMPLATES_DIR
from backend.api.AR.ar_processor import (
    process_ar_registry,
    RegistryMismatchError as ARMismatchError,
    CurrencyReviewRequiredError,
)
from backend.api.AR.ar_validator import validate_ar_files
from backend.report_generator import generate_ar_validation_report

router = APIRouter(tags=["Accounts Receivable"])

AR_TEMPLATE_PATH = os.path.join(TEMPLATES_DIR, "AR_TEMPLATE.xlsx")
AR_CURRENCY_DUMP_PATH = os.path.join(REPORTS_DIR, "AR_Currency_Mismatch_Deleted.xlsx")
AR_REPORT_PATH = os.path.join(REPORTS_DIR, "AR_Validation_Report.pdf")


@router.post("/process-ar")
async def process_ar(
    file: UploadFile = File(...),
    currency_action: str = Form(None),
):
    """
    POST endpoint that takes the AR Registry Excel file and returns the
    populated AR Data Load template.

    If the registry contains company-code / currency mismatches and no
    `currency_action` was supplied, no file is generated — a JSON review
    payload is returned instead so the frontend can prompt the user to
    choose "keep" (highlight mismatches red) or "delete" (drop the rows,
    available via /download-ar-currency-dump). Re-call with the chosen
    `currency_action` to proceed.
    """
    if not file.filename.lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="Only Excel files (.xlsx, .xls) are accepted.")

    try:
        file_bytes = await file.read()
        reg_io = io.BytesIO(file_bytes)

        out_buf, validation_errors = process_ar_registry(
            reg_io,
            template_path=AR_TEMPLATE_PATH,
            currency_action=currency_action,
        )

        currency_review = getattr(out_buf, "currency_review", None)
        response_headers = {
            "Content-Disposition": "attachment; filename=AR_Data_Load_filled.xlsx",
            "X-Validation-Error-Count": str(len(validation_errors)),
        }

        if currency_review:
            dump_buffer = currency_review.get("dump_buffer")
            if dump_buffer is not None:
                with open(AR_CURRENCY_DUMP_PATH, "wb") as dump_file:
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

        return StreamingResponse(
            out_buf,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=response_headers,
        )

    except CurrencyReviewRequiredError as e:
        return e.review_payload
    except ARMismatchError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Error processing AR registry: {str(e)}")


@router.get("/download-ar-currency-dump")
async def download_ar_currency_dump():
    """
    Downloads the Excel file of rows removed from the last AR migration
    run because of a company code / currency mismatch (only produced
    when /process-ar was called with currency_action="delete").
    """
    if not os.path.exists(AR_CURRENCY_DUMP_PATH):
        raise HTTPException(
            status_code=404,
            detail=(
                "No deleted-records file is available yet. Run "
                "/process-ar with currency_action=\"delete\" first."
            ),
        )

    return FileResponse(
        path=AR_CURRENCY_DUMP_PATH,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="AR_Currency_Mismatch_Deleted.xlsx",
    )


@router.post("/validate-ar")
async def validate_ar(
    registry_file: UploadFile = File(...),
    filled_file: UploadFile = File(...)
):
    """
    Validate an ECC AR registry against the previously generated
    S/4 Customer Open Items file.
    """
    if not registry_file.filename.lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="ECC registry must be an Excel file (.xlsx or .xls).")

    if not filled_file.filename.lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="S/4 filled file must be an Excel file (.xlsx or .xls).")

    try:
        registry_bytes = await registry_file.read()
        filled_bytes = await filled_file.read()

        registry_io = io.BytesIO(registry_bytes)
        filled_io = io.BytesIO(filled_bytes)

        result = validate_ar_files(
            registry_file=registry_io,
            filled_file=filled_io,
        )

        generate_ar_validation_report(
            validation_payload=result,
            output_path=AR_REPORT_PATH,
            source_file_name=registry_file.filename,
            target_file_name=filled_file.filename,
        )

        result["report_available"] = True
        result["report_file"] = "AR_Validation_Report.pdf"

        return result

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Error validating AR files: {str(e)}")


@router.get("/download-ar-report")
async def download_ar_report():
    if not os.path.exists(AR_REPORT_PATH):
        raise HTTPException(status_code=404, detail="AR validation report has not been generated yet.")

    return FileResponse(
        path=AR_REPORT_PATH,
        media_type="application/pdf",
        filename="AR_Validation_Report.pdf",
    )