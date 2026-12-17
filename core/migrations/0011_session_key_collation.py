"""Make session keys case-sensitive so mixed-case ids stay unique."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0010_poc_tech_evaluation_label"),
        ("sessions", "0001_initial"),
    ]

    operations = [
        migrations.RunSQL(
            sql=(
                "ALTER TABLE django_session "
                "MODIFY session_key varchar(40) "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL"
            ),
            reverse_sql=(
                "ALTER TABLE django_session "
                "MODIFY session_key varchar(40) "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci NOT NULL"
            ),
        ),
    ]
