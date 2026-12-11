from django.db import migrations

TABLES = ("bank_transaction", "bank_reversalrequest", "fraud_riskassessment")

FORBID = """
CREATE FUNCTION forbid_ledger_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% rows are part of the permanent record and cannot be deleted', TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END $$;
""" + "".join(
    f"CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION forbid_ledger_delete();\n"
    for table in TABLES
)

ALLOW = "".join(f"DROP TRIGGER {table}_no_delete ON {table};\n" for table in TABLES) + (
    "DROP FUNCTION forbid_ledger_delete();"
)


class Migration(migrations.Migration):
    dependencies = [
        ("bank", "0001_initial"),
        ("fraud", "0001_initial"),
    ]

    operations = [migrations.RunSQL(FORBID, ALLOW)]
