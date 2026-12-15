"""
Load the monthly DLA FLIS extract into quote_flis_* (see quote/services/flis_load.py).

    python manage.py load_flis --part /home/Reference.zip --cage /home/CAGE.zip --by "Operator Name"
    python manage.py load_flis --part /home/Reference.zip --cage /home/CAGE.zip --by "Operator Name" --dry-run
"""
from django.core.management.base import BaseCommand, CommandError

from quote.services import flis_load


class Command(BaseCommand):
    help = 'Load DLA FLIS part + CAGE files (PUB LOG) for the NSN Sources page. Run by hand monthly.'

    def add_arguments(self, parser):
        parser.add_argument('--part', required=True, help='Reference.zip or V_FLIS_PART.CSV')
        parser.add_argument('--cage', required=True, help='CAGE.zip or P_CAGE.CSV')
        parser.add_argument('--by', required=True, help='Who ran the load (stored on the audit row)')
        parser.add_argument('--dry-run', action='store_true', help='Read both files and print counts; write nothing')

    def handle(self, *args, **options):
        try:
            result = flis_load.run_load(
                options['part'], options['cage'], options['by'],
                dry_run=options['dry_run'], log=self.stdout.write,
            )
        except flis_load.FlisLoadError as exc:
            raise CommandError(str(exc)) from exc

        out = self.stdout.write
        out('')
        out('DRY RUN: nothing was written.' if result.dry_run else f'Load {result.load_id} is now CURRENT.')
        out(f'Part file: {result.part_file} ({result.part_encoding})')
        out(f'CAGE file: {result.cage_file} ({result.cage_encoding})')
        out(f'NIINs wanted: {result.niins_wanted:,}   CAGEs wanted: {result.cages_wanted:,}')
        out(f'Part rows read: {result.part_rows_read:,}   kept: {result.part_rows_kept:,}')
        for reason, count in sorted(result.part_skips.items()):
            out(f'  skipped - {reason}: {count:,}')
        out(f'CAGE rows read: {result.cage_rows_read:,}   kept: {result.cage_rows_kept:,}')
        for reason, count in sorted(result.cage_skips.items()):
            out(f'  skipped - {reason}: {count:,}')
        out(f'Elapsed: {result.elapsed:.1f} s')
        if result.cleanup_error:
            self.stderr.write(
                'The new load is CURRENT, but removing the old snapshot rows failed '
                f'({result.cleanup_error}). They are invisible to the page and will be removed by the next '
                'successful load.'
            )
        else:
            self.stdout.write(self.style.SUCCESS('Done.'))
