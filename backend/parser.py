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
from line_items import parse_table, complete_item_taxes, cluster_words, row_text, decimal_value
from rules_parser import parse_header, tokenise, restore_field, FIELDS, normalise_date
def external_ai_enabled():
    return os.getenv("EXTERNAL_AI_ENABLED", "false").strip().lower() == "true"


def _groq_client():
    if not external_ai_enabled():
        raise RuntimeError("External AI disabled")
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        raise RuntimeError("External AI enabled without GROQ_API_KEY")
    return Groq(api_key=key, timeout=30.0, max_retries=0)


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


MAX_IMAGE_PIXELS = 16_000_000
MAX_PAGE_WORDS = 50_000


def check_pixel_budget(width, height):
    if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
        raise ValueError("Image or PDF page too large")


def _ocr_words(image):
    check_pixel_budget(image.width, image.height)
    processed = preprocess_image(image)
    try:
        d = pytesseract.image_to_data(processed, output_type=pytesseract.Output.DICT, timeout=30)
        return [(x, y, x+w, y+h, t) for x,y,w,h,t in zip(
            d["left"], d["top"], d["width"], d["height"], d["text"]) if t.strip()]
    finally:
        processed.close()


def _header_text(words):
    """Keep distant side-by-side party columns distinct."""
    rows = cluster_words(words)
    split_x = None
    result = []
    for row in rows:
        text = row_text(row)
        if any(label in text.lower() for label in ("seller", "supplier", "bill from")) and any(label in text.lower() for label in ("buyer", "bill to", "customer")):
            buyer = next((w for w in row if str(w[4]).lower() in ("buyer", "customer")), None)
            if buyer is None:
                buyer = next((w for w in row if str(w[4]).lower() == "bill" and w[0] > row[0][0]+30), None)
            if buyer:
                split_x = buyer[0] - 4
        if split_x is not None:
            left = [w for w in row if w[0] < split_x]
            right = [w for w in row if w[0] >= split_x]
            if left and right:
                text = row_text(left) + " | " + row_text(right)
        result.append(text)
    return result


def extract_document(file_bytes, content_type):
    texts, items = [], []
    columns = None
    max_pages = max(1, min(50, int(os.getenv("MAX_PDF_PAGES", "10"))))
    if "pdf" in content_type.lower():
        with fitz.open(stream=file_bytes, filetype="pdf") as doc:
            if doc.needs_pass or len(doc) > max_pages:
                raise ValueError("Encrypted PDF or page limit exceeded")
            for page in doc:
                check_pixel_budget(page.rect.width * (200/72), page.rect.height * (200/72))
                words = page.get_text("words")
                if len(words) > MAX_PAGE_WORDS:
                    raise ValueError("PDF page text limit exceeded")
                if sum(len(w[4]) for w in words) < 40:
                    mat = fitz.Matrix(200/72, 200/72)
                    if page.rect.width * page.rect.height * (200/72)**2 > 16_000_000:
                        raise ValueError("PDF page too large")
                    pix = page.get_pixmap(matrix=mat, alpha=False)
                    with Image.open(io.BytesIO(pix.tobytes("png"))) as image:
                        words = _ocr_words(image)
                    columns = None
                texts.extend(_header_text(words))
                parsed, columns = parse_table(words, columns)
                items.extend(parsed)
    else:
        with Image.open(io.BytesIO(file_bytes)) as image:
            words = _ocr_words(image)
        texts.extend(_header_text(words))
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
    client = _groq_client()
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
    try:
        raw_text, items = extract_document(file_bytes, content_type)
    except Exception as exc:
        log.warning("document_extraction_failed", error_type=type(exc).__name__)
        return {"status": "failed", "error": "Invalid document or extraction limit exceeded."}
    if not raw_text.strip():
        return {"status": "failed", "error": "Could not extract text from file."}
    data = parse_header(raw_text)
    missing = [k for k in FIELDS if data.get(k) is None and k != 'invoice_date']  # Never infer invoice date from unrelated dates.
    if missing and external_ai_enabled():
        redacted, mapping = tokenise(raw_text)
        prompt = ("Extract only these missing invoice fields as JSON: " + ", ".join(missing)
                  + ". Values must be opaque TOKEN_00000 identifiers, or space-separated identifiers; "
                  "never guess or emit literal values. Return null when uncertain. Document:\n" + redacted)
        try:
            response = _call_groq_with_retry(prompt)
            candidate = json.loads(response[response.index("{"):response.rindex("}")+1])
            for field in missing:
                value = restore_field(candidate.get(field), mapping)
                if field in ("subtotal", "cgst", "sgst", "igst", "total"):
                    number = decimal_value(value)
                    value = str(number) if number is not None else None
                if value:
                    data[field] = value
        except Exception as exc:
            log.warning("external_extraction_failed", error_type=type(exc).__name__)
    data["invoice_date"] = normalise_date(data.get("invoice_date"))
    data["items"] = complete_item_taxes(items, data)
    data["status"] = "completed"
    data["missing_fields"] = [k for k in FIELDS if data.get(k) is None]
    return data
