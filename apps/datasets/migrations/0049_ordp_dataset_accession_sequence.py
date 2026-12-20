from django.db import migrations


FORWARD_SQL = """
CREATE SEQUENCE IF NOT EXISTS datasets_ordp_accession_seq START WITH 10001;
"""

REVERSE_SQL = """
DROP SEQUENCE IF EXISTS datasets_ordp_accession_seq;
"""


class Migration(migrations.Migration):

    dependencies = [
        ("datasets", "0048_remove_datasetproposal_one_active_proposal_per_dataset_and_more"),
    ]

    operations = [
        migrations.RunSQL(
            sql=FORWARD_SQL,
            reverse_sql=REVERSE_SQL,
        ),
    ]
