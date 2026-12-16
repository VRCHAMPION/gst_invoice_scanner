BEGIN;
ALTER TABLE public.invoices ADD COLUMN IF NOT EXISTS original_filename varchar(255);
COMMIT;
