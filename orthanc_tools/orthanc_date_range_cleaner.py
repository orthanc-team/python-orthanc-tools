'''
# Summary
Deletes all the studies whose StudyDate is inside a date range, except the ones
that were recently stored/modified in Orthanc (LastUpdate check).

# How it works
- Studies are selected with their StudyDate (inclusive range, format YYYYMMDD).
  Both bounds are required: Orthanc is queried with ONE DAY AT A TIME (exact StudyDate match),
  and the studies of a day are deleted before moving on to the next day.
- A study found in the range is KEPT if its Orthanc 'LastUpdate' is more recent than
  `now - min_last_update_age`. This protects old studies that just received new data.
  (A study without any LastUpdate is also kept, to stay on the safe side.)
- Candidates are collected first (paginated, so 'LimitFindResults' is not an issue),
  then deleted. A study that can not be deleted is logged and skipped: no endless loop.
- `dry_run` only logs what would be deleted.

# Examples
Delete the studies dated 2015 which were not updated in the last 30 days:

python3 orthanc_date_range_cleaner.py --orthanc_url=http://localhost:8042 --orthanc_user=orthanc \
    --orthanc_pwd=orthanc --from_study_date=20150101 --to_study_date=20151231 \
    --min_last_update_age_days=30 --dry_run

Same, but run every day at 02:30 (without --execution_time, it runs once and exits):

python3 orthanc_date_range_cleaner.py ... --execution_time=02:30

All the arguments can also be provided through environment variables
(ORTHANC_URL, ORTHANC_USER, ORTHANC_PWD, ORTHANC_API_KEY, FROM_STUDY_DATE, TO_STUDY_DATE,
MIN_LAST_UPDATE_AGE_DAYS, PAGE_SIZE, DRY_RUN, EXECUTION_TIME, VERBOSE_ENABLED).
'''

import argparse
import datetime
import logging
import os
import time
from typing import Iterator, List, Optional, Union

import schedule
from orthanc_api_client import OrthancApiClient, helpers

logger = logging.getLogger(__name__)

DateLike = Union[str, datetime.date, None]


class OrthancDateRangeCleaner:

    def __init__(self,
                 api_client: OrthancApiClient,
                 from_study_date: DateLike,
                 to_study_date: DateLike,
                 min_last_update_age: datetime.timedelta = datetime.timedelta(days=7),
                 page_size: int = 100,
                 dry_run: bool = False,
                 execution_time: Optional[str] = None
                 ):
        '''
        from_study_date, to_study_date: inclusive bounds, 'YYYYMMDD' string or date object. Both are required.
        min_last_update_age: studies updated more recently than this are kept (even if their StudyDate is in the range).
        page_size: number of studies requested per query. Must be <= Orthanc 'LimitFindResults' (if set).
        dry_run: if True, nothing is deleted, the studies are only logged.
        execution_time: 'HH:MM' (or 'HH:MM:SS'). If None, the clean up is run only once.
        '''
        self._api_client = api_client
        self._from_date = self._parse_date(from_study_date)
        self._to_date = self._parse_date(to_study_date)

        if self._from_date is None or self._to_date is None:
            raise ValueError("Both 'from_study_date' and 'to_study_date' are required.")
        if self._from_date > self._to_date:
            raise ValueError("'from_study_date' must not be after 'to_study_date'.")
        if min_last_update_age < datetime.timedelta(0):
            raise ValueError("'min_last_update_age' must not be negative.")
        if page_size < 1:
            raise ValueError("'page_size' must be >= 1.")

        self._min_last_update_age = min_last_update_age
        self._page_size = page_size
        self._dry_run = dry_run
        self._execution_time = execution_time

    @staticmethod
    def _parse_date(value: DateLike) -> Optional[datetime.date]:
        if value is None or value == '':
            return None
        if isinstance(value, datetime.datetime):
            return value.date()
        if isinstance(value, datetime.date):
            return value
        return datetime.datetime.strptime(str(value), '%Y%m%d').date()

    def _days(self) -> Iterator[datetime.date]:
        '''Yields every day of the range, bounds included.'''
        day = self._from_date
        while day <= self._to_date:
            yield day
            day += datetime.timedelta(days=1)

    @staticmethod
    def _utc_now() -> datetime.datetime:
        # Orthanc stores 'LastUpdate' in UTC
        return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

    def _is_recently_updated(self, study, limit_datetime: datetime.datetime) -> bool:
        raw_last_update = study.info.last_update      # already in the 'find' answer: no extra request
        last_update = helpers.from_orthanc_datetime(raw_last_update)
        if last_update is None:
            logger.warning(f"Study {study.orthanc_id} has no LastUpdate, it will be kept.")
            return True
        return last_update > limit_datetime

    def get_studies_to_delete(self, day: datetime.date, limit_datetime: datetime.datetime) -> List[str]:
        '''
        Returns the Orthanc ids of the studies of this single day which were not updated recently.
        '''
        to_delete = []
        kept_recent = 0
        since = 0

        while True:
            studies = self._api_client.studies.find(
                query={'StudyDate': helpers.to_dicom_date(day)},     # exact match: a single day
                limit=self._page_size,
                since=since,
                # stable ordering, so that pages don't overlap
                order_by=[{"Type": "Metadata", "Key": "LastUpdate", "Direction": "ASC"}]
            )

            for study in studies:
                if self._is_recently_updated(study, limit_datetime):
                    kept_recent += 1
                else:
                    to_delete.append(study.orthanc_id)

            if len(studies) < self._page_size:
                break
            since += self._page_size

        if to_delete or kept_recent:
            logger.info(f"{day.isoformat()}: {len(to_delete)} studies to delete "
                        f"({kept_recent} kept because they were updated recently).")
        else:
            logger.debug(f"{day.isoformat()}: no study.")
        return to_delete

    def clean(self):
        limit_datetime = self._utc_now() - self._min_last_update_age
        logger.info(f"Starting clean up{' (DRY RUN)' if self._dry_run else ''}: StudyDate from "
                    f"{self._from_date.isoformat()} to {self._to_date.isoformat()}, "
                    f"keeping studies with LastUpdate after {limit_datetime.isoformat(sep=' ', timespec='seconds')} UTC...")

        deleted = 0
        failed = 0

        for day in self._days():
            try:
                ids_to_delete = self.get_studies_to_delete(day, limit_datetime)
            except Exception as ex:
                failed += 1
                logger.error(f"Could not query the studies of {day.isoformat()}: {str(ex)}")
                continue

            for orthanc_id in ids_to_delete:
                try:
                    if self._dry_run:
                        logger.info(f"[dry run] would delete study {orthanc_id} from {day.isoformat()}")
                    else:
                        logger.info(f"Deleting study {orthanc_id} from {day.isoformat()}...")
                        # ignore_errors: a study already deleted in the meantime is not an error
                        self._api_client.studies.delete(orthanc_id, ignore_errors=True)
                    deleted += 1
                except Exception as ex:
                    failed += 1
                    logger.error(f"Could not delete study {orthanc_id}: {str(ex)}")

        logger.info(f"Clean up done! {'Would have deleted' if self._dry_run else 'Deleted'}: {deleted} - Errors: {failed}")

    def execute(self):
        logger.info("----- Initializing Orthanc Date Range Cleaner...")
        if self._execution_time is None:
            self.clean()
        else:
            schedule.every().day.at(self._execution_time).do(self.clean)
            while True:
                schedule.run_pending()
                time.sleep(1)


def _env_or_arg(env_name: str, arg_value):
    return os.environ.get(env_name, arg_value)


def _to_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).lower() in ('1', 'true', 'yes', 'on')


if __name__ == '__main__':
    level = logging.DEBUG if os.environ.get('VERBOSE_ENABLED') else logging.INFO
    logging.basicConfig(level=level, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')

    parser = argparse.ArgumentParser(description='Delete the studies of a StudyDate range, except the recently updated ones.')
    parser.add_argument('--orthanc_url', type=str, default=None, help='Orthanc url')
    parser.add_argument('--orthanc_user', type=str, default=None, help='Orthanc user name')
    parser.add_argument('--orthanc_pwd', type=str, default=None, help='Orthanc password')
    parser.add_argument('--orthanc_api_key', type=str, default=None, help='Orthanc api-key')
    parser.add_argument('--from_study_date', type=str, default=None, required=False, help='First StudyDate to delete (YYYYMMDD, inclusive) - required')
    parser.add_argument('--to_study_date', type=str, default=None, required=False, help='Last StudyDate to delete (YYYYMMDD, inclusive) - required')
    parser.add_argument('--min_last_update_age_days', type=float, default=7,
                        help='Studies updated in Orthanc more recently than this number of days are kept (default: 7)')
    parser.add_argument('--page_size', type=int, default=100, help='Number of studies per query (<= LimitFindResults)')
    parser.add_argument('--dry_run', action='store_true', default=False, help='Only log what would be deleted')
    parser.add_argument('--execution_time', type=str, default=None,
                        help='Run every day at this time (format: 23:30 or 23:30:14). If not set, runs once.')

    args = parser.parse_args()

    orthanc_url = _env_or_arg("ORTHANC_URL", args.orthanc_url)
    orthanc_user = _env_or_arg("ORTHANC_USER", args.orthanc_user)
    orthanc_pwd = _env_or_arg("ORTHANC_PWD", args.orthanc_pwd)
    orthanc_api_key = _env_or_arg("ORTHANC_API_KEY", args.orthanc_api_key)

    if orthanc_api_key is not None:
        api_client = OrthancApiClient(orthanc_url, headers={"api-key": orthanc_api_key})
    else:
        api_client = OrthancApiClient(orthanc_url, user=orthanc_user, pwd=orthanc_pwd)

    cleaner = OrthancDateRangeCleaner(
        api_client=api_client,
        from_study_date=_env_or_arg("FROM_STUDY_DATE", args.from_study_date),
        to_study_date=_env_or_arg("TO_STUDY_DATE", args.to_study_date),
        min_last_update_age=datetime.timedelta(days=float(_env_or_arg("MIN_LAST_UPDATE_AGE_DAYS", args.min_last_update_age_days))),
        page_size=int(_env_or_arg("PAGE_SIZE", args.page_size)),
        dry_run=_to_bool(_env_or_arg("DRY_RUN", args.dry_run)),
        execution_time=_env_or_arg("EXECUTION_TIME", args.execution_time)
    )

    cleaner.execute()