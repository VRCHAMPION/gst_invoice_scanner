from PIL import Image, ImageFilter, ImageOps
import os
import io
import json
import time
import structlog
from dotenv import load_dotenv

load_dotenv()

# Restrict Tesseract to a single thread to prevent CPU starvation on low-resource machines
os.environ["OMP_THREAD_LIMIT"] = "1"
os.environ["OMP_NUM_THREADS"] = "1"

from groq import Groq
import pytesseract
import fitz  # PyMuPDF
from line_items import parse_table, complete_item_taxes, cluster_words, row_text
_GROQ_API_KEY = os.getenv("GROQ_API_KEY")
if not _GROQ_API_KEY:
    raise ValueError("GROQ_API_KEY environment variable is missing")
_GROQ_API_KEY = _GROQ_API_KEY.strip()

client = Groq(api_key=_GROQ_API_KEY, timeout=30.0, max_retries=0)
log = structlog.get_logger()

# Windows users: uncomment and set tesseract path if needed
# pytesseract.pytesseract.tesseract_cmd = r'C:\Program Files\Tesseract-OCR\tesseract.exe'


def preprocess_image(image: Image.Image) -> Image.Image:
    """Preprocess image for better OCR accuracy."""
    # Resize large images to save memory (max 2000px width)
    max_width = 2000
    if image.width > max_width:
        ratio = max_width / image.width
        new_size = (max_width, int(image.height * ratio))
        image = image.resize(new_size, Image.Resampling.LANCZOS)
    
    gray = ImageOps.grayscale(image)
    gray = ImageOps.autocontrast(gray, cutoff=2)
    gray = gray.filter(ImageFilter.SHARPEN)
    # Binary threshold at 128 works well for most invoices
    gray = gray.point(lambda x: 0 if x < 128 else 255, '1').convert('L')
    return gray


def _ocr_words(image):
    if image.width * image.height > 16_000_000:
        raise ValueError("Image too large")
    processed = preprocess_image(image)
    try:
        d = pytesseract.image_to_data(processed, output_type=pytesseract.Output.DICT, timeout=30)
        return [(x, y, x+w, y+h, t) for x,y,w,h,t in zip(
            d["left"], d["top"], d["width"], d["height"], d["text"]) if t.strip()]
    finally:
        processed.close()


def extract_document(file_bytes, content_type):
    texts, items = [], []
    columns = None
    max_pages = max(1, min(50, int(os.getenv("MAX_PDF_PAGES", "10"))))
    if "pdf" in content_type.lower():
        with fitz.open(stream=file_bytes, filetype="pdf") as doc:
            if doc.needs_pass or len(doc) > max_pages:
                raise ValueError("Encrypted PDF or page limit exceeded")
            for page in doc:
                words = page.get_text("words")
                if sum(len(w[4]) for w in words) < 40:
                    mat = fitz.Matrix(200/72, 200/72)
                    if page.rect.width * page.rect.height * (200/72)**2 > 16_000_000:
                        raise ValueError("PDF page too large")
                    pix = page.get_pixmap(matrix=mat, alpha=False)
                    with Image.open(io.BytesIO(pix.tobytes("png"))) as image:
                        words = _ocr_words(image)
                    columns = None
                texts.extend(row_text(row) for row in cluster_words(words))
                parsed, columns = parse_table(words, columns)
                items.extend(parsed)
    else:
        with Image.open(io.BytesIO(file_bytes)) as image:
            words = _ocr_words(image)
        texts.extend(row_text(row) for row in cluster_words(words))
        items, _ = parse_table(words)
    return "\n".join(texts), items


def extract_raw_text(file_bytes, content_type):
    try:
        return extract_document(file_bytes, content_type)[0]
    except fitz.FileDataError:
        return "ERROR_CORRUPT_FILE"
    except Exception:
        return "ERROR_EXTRACTION_FAILURE"


def _call_groq_with_retry(prompt: str, max_attempts: int = 3) -> str:
    """Call Groq API with exponential backoff on rate limit errors."""
    delays = [2, 4, 8]
    
    for attempt in range(max_attempts):
        try:
            response = client.chat.completions.create(
                model="openai/gpt-oss-120b",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=2048,
            )
            log.info("groq_success", attempt=attempt + 1)
            return response.choices[0].message.content
        except Exception as e:
            error_msg = str(e)
            if "rate_limit" in error_msg.lower() or "429" in error_msg:
                if attempt < max_attempts - 1:
                    wait = delays[attempt]
                    log.warning("groq_retry", attempt=attempt + 1, wait_seconds=wait)
                    time.sleep(wait)
                else:
                    log.error("groq_exhausted_retries")
                    raise
            else:
                log.error("groq_api_error", error_type=type(e).__name__)
                raise


def extract_invoice_data(file_bytes: bytes, content_type: str) -> dict:
    """Extract structured invoice data using OCR + LLM."""
    
    try:
        raw_text, items = extract_document(file_bytes, content_type)
    except Exception as exc:
        log.warning('document_extraction_failed', error_type=type(exc).__name__)
        return {'status': 'failed', 'error': 'Invalid document or extraction limit exceeded.'}

    if raw_text == "ERROR_CORRUPT_FILE":
        return {"status": "failed", "error": "The uploaded PDF is corrupted or encrypted."}
    if raw_text == "ERROR_EXTRACTION_FAILURE" or not raw_text.strip():
        log.warning("ocr_empty_result")
        return {"status": "failed", "error": "Could not extract text from file."}

    # Use Groq LLM to parse OCR text into structured JSON
    # XML tags prevent prompt injection from malicious PDFs
    prompt = f"""You are a JSON data extractor for Indian GST invoices. Extract invoice data from the text inside <raw_text> tags.
Return ONLY valid JSON with exactly these keys (use null if not found):
  "seller_name", "seller_gstin", "buyer_name", "buyer_gstin",
  "invoice_number", "invoice_date", "subtotal", "cgst", "sgst", "igst", "total"

Key rules:
- "subtotal" = taxable value / net amount BEFORE taxes
- "cgst" = Central GST amount (look for CGST, C-GST, Central Tax)
- "sgst" = State GST amount (look for SGST, S-GST, State Tax, UTGST)
- "igst" = Integrated GST (look for IGST, I-GST, Integrated Tax)
- "total" = final grand total AFTER all taxes
- Extract numeric values only (no currency symbols)
- For GSTIN: 15-character alphanumeric code (e.g. 27ABCDE1234F1Z5)
- invoice_date: preserve the exact format found (DD/MM/YYYY or DD-MM-YYYY)

Example:
Input: "ABC Tech GSTIN 27ABCDE1234F1Z5 Invoice INV-1045 Date 15-10-2024 To XYZ Corp GSTIN 27XYZAB5678C1Z2 Taxable Value 5000 CGST @9% 450 SGST @9% 450 Grand Total 5900"
Output: {{"seller_name":"ABC Tech","seller_gstin":"27ABCDE1234F1Z5","buyer_name":"XYZ Corp","buyer_gstin":"27XYZAB5678C1Z2","invoice_number":"INV-1045","invoice_date":"15-10-2024","subtotal":5000.0,"cgst":450.0,"sgst":450.0,"igst":null,"total":5900.0}}

<raw_text>
{raw_text[:5000]}
</raw_text>"""

    try:
        raw_json = _call_groq_with_retry(prompt)
        
        start_idx = raw_json.find('{')
        end_idx = raw_json.rfind('}')

        if start_idx == -1 or end_idx == -1:
            log.error("llm_no_json_found")
            raise ValueError("No JSON object found in response")

        cleaned_json = raw_json[start_idx:end_idx + 1]
        data = json.loads(cleaned_json)
        data["status"] = "completed"

        subtotal = data.get("subtotal") or 0
        cgst     = data.get("cgst") or 0
        sgst     = data.get("sgst") or 0
        igst     = data.get("igst") or 0
        total    = data.get("total") or 0

        # Never invent a tax split when the place of supply is unknown.

        # Auto-calculate total when LLM failed to extract it
        if not data.get("total") and subtotal:
            data["total"] = round(subtotal + cgst + sgst + igst, 2)

        data['items'] = complete_item_taxes(items, data)
        return data


    except json.JSONDecodeError as e:
        log.error("llm_json_decode_failed", error_type=type(e).__name__)
        return {"status": "failed", "error": "Failed to parse OCR text into structured data."}
    except Exception as e:
        log.error("llm_parse_failed", error_type=type(e).__name__)
        return {"status": "failed", "error": "Failed to parse invoice data."}
