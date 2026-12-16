BEGIN;
CREATE TABLE IF NOT EXISTS public.invoice_items (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 invoice_id uuid NOT NULL REFERENCES public.invoices(id) ON DELETE CASCADE,
 serial_number integer NOT NULL,
 description text, hsn_sac varchar(8), quantity numeric(18,4), unit text,
 rate numeric(18,4), discount numeric(18,2), taxable_value numeric(18,2),
 gst_rate numeric(6,3), cgst numeric(18,2), sgst numeric(18,2),
 igst numeric(18,2), line_total numeric(18,2),
 CONSTRAINT uq_invoice_item_serial UNIQUE(invoice_id, serial_number)
);
CREATE INDEX IF NOT EXISTS ix_invoice_items_invoice_id ON public.invoice_items(invoice_id);
-- Until the dedicated RLS migration, do not expose this table via PostgREST.
REVOKE ALL ON public.invoice_items FROM anon, authenticated;
COMMIT;
