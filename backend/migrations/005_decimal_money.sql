BEGIN;
ALTER TABLE public.invoices
 ALTER COLUMN subtotal TYPE numeric(18,2) USING round(subtotal::numeric,2),
 ALTER COLUMN cgst TYPE numeric(18,2) USING round(cgst::numeric,2),
 ALTER COLUMN sgst TYPE numeric(18,2) USING round(sgst::numeric,2),
 ALTER COLUMN igst TYPE numeric(18,2) USING round(igst::numeric,2),
 ALTER COLUMN total TYPE numeric(18,2) USING round(total::numeric,2);
ALTER TABLE public.vendors
 ALTER COLUMN total_amount TYPE numeric(18,2) USING round(total_amount::numeric,2),
 ALTER COLUMN total_invoices TYPE integer USING total_invoices::integer;
COMMIT;
