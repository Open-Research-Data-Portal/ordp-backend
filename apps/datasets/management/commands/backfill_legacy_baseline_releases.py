from django.core.management.base import BaseCommand, CommandError

from apps.datasets.services.legacy_baseline import backfill_legacy_baseline_releases


class Command(BaseCommand):
    help = (
        "Create immutable N.0.0 V2 baseline releases for published V1 datasets "
        "whose complete file manifests can be verified in object storage."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dataset-id", default=None)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        result = backfill_legacy_baseline_releases(
            dataset_id=options["dataset_id"],
            dry_run=dry_run,
        )
        action = "Would create" if dry_run else "Created"
        count = result["would_create_count"] if dry_run else result["created_count"]

        self.stdout.write("=" * 70)
        self.stdout.write(f"LEGACY VERSION MIGRATION REPORT {'(DRY RUN)' if dry_run else '(EXECUTED)'}")
        self.stdout.write("=" * 70)
        self.stdout.write(
            f"Scanned: {result['scanned_count']} | {action}: {count} | "
            f"Already baselined: {result['skipped_count']} | "
            f"Unverifiable / Remediation: {len(result['unverifiable_dataset_ids'])}"
        )
        self.stdout.write("-" * 70)

        if result.get("eligible_datasets"):
            self.stdout.write(self.style.SUCCESS(f"\n[Eligible for Baseline: {len(result['eligible_datasets'])}]"))
            for entry in result["eligible_datasets"]:
                self.stdout.write(
                    f"  - {entry['dataset_id']} | Legacy v{entry['legacy_version']} -> Target SemVer: {entry['target_semver']} "
                    f"| Files: {entry['file_count']} | Title: \"{entry['title']}\""
                )

        if result.get("version_discrepancies"):
            self.stdout.write(self.style.WARNING(f"\n[Version Discrepancies (Preserved): {len(result['version_discrepancies'])}]"))
            for disc in result["version_discrepancies"]:
                self.stdout.write(
                    f"  - {disc['dataset_id']} | Legacy v{disc['legacy_version']} vs Existing V2 Release v{disc['existing_v2_version']} "
                    f"| Title: \"{disc['title']}\" -> {disc['remediation']}"
                )

        if result.get("remediation_report"):
            self.stdout.write(self.style.ERROR(f"\n[Remediation Required: {len(result['remediation_report'])}]"))
            for item in result["remediation_report"]:
                if item.get("action") == "preserved_existing_release":
                    continue
                self.stdout.write(
                    f"  - {item['dataset_id']} | Legacy v{item.get('legacy_version', '?')} | Title: \"{item.get('title', '')}\"\n"
                    f"    Reason: {item.get('reason')}\n"
                    f"    Advice: {item.get('remediation')}"
                )

        if result.get("errors") and not dry_run:
            raise CommandError(
                "One or more datasets could not be baselined. No unverified release was created."
            )

