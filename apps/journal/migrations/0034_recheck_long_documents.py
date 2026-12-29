"""Check long documents again that may have been marked clean after a partial read.

The privacy checker used to stop when it ran out of time on a long text and
still report the text as checked, so nothing went back to the unread part. This
puts long "checked" documents back in the hourly sweep's queue. Only the receipt
changes, never the document.
"""

from django.db import migrations
from django.db.models.functions import Length

# In production every read that was cut short was of a text above this length.
LONG_TEXT_CHARS = 8191


def queue_long_documents(apps, schema_editor):
    Document = apps.get_model("journal", "Document")
    rows = (
        Document.objects.annotate(_chars=Length("markdown"))
        .filter(_chars__gt=LONG_TEXT_CHARS, pii_receipts__markdown__state="placeholder")
        .values_list("pk", "pii_receipts")
    )
    for pk, receipts in list(rows):
        receipt = {**receipts["markdown"], "state": "unconfirmed", "reason": "recheck-long-text"}
        receipt.pop("repair_attempts", None)
        # Leave a document alone if someone saved it in the meantime.
        Document.objects.filter(pk=pk, pii_receipts=receipts).update(pii_receipts={**receipts, "markdown": receipt})


class Migration(migrations.Migration):
    dependencies = [("journal", "0033_journal_append_op")]

    operations = [migrations.RunPython(queue_long_documents, migrations.RunPython.noop)]
