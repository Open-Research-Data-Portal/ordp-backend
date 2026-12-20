import uuid
from datetime import datetime
from django.db import connection
from django.db.models import Q, F, Exists, OuterRef, Count, Sum
from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
from apps.datasets.models import Dataset, Bookmark, Contributor, DatasetFile
from datetime import timedelta
from django.utils import timezone

ORDER_BY_MAP = {
    "newest": "-created_at",
    "title": "title",
    "popular": "-popularity",
    "downloads": "-download_count",
}

FILE_SIZE_MAP = {
    "small":  (0, 1 * 1024 * 1024),
    "medium": (1 * 1024 * 1024, 50 * 1024 * 1024),
    "large":  (50 * 1024 * 1024, None),
}
class InvalidFilterError(Exception):
    """Raised when a filter query param is present but badly formatted."""
    pass


def _parse_date(value, param_name):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise InvalidFilterError(f"{param_name} must be in YYYY-MM-DD format.")
    
def _parse_uuid(value, param_name):
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise InvalidFilterError(f"{param_name} must be a valid UUID.")

def _parse_positive_int(value, param_name):
    if not value.lstrip("-").isdigit() or value.lstrip("-").strip() == "" or value.startswith("-"):
        raise InvalidFilterError(f"{param_name} must be a non-negative integer.")
    return int(value)


def _dataset_supports_archive_columns():
    """Return True only when the deployed dataset table already has the archive columns.

    The archive/unarchive feature should only constrain the visible queryset when
    the matching database schema is present. This keeps the query layer compatible
    with older deployments that have not yet run the archive migration.
    """
    try:
        cursor = connection.cursor()
        columns = connection.introspection.get_table_description(cursor, Dataset._meta.db_table)
        return any(column.name == "is_archived" for column in columns)
    except Exception:
        return False


def visible_datasets_queryset():
    qs = Dataset.objects.filter(
        is_active=True,
        status=Dataset.Status.PUBLISHED,
    ).exclude(visibility=Dataset.Visibility.PRIVATE)

    if _dataset_supports_archive_columns():
        qs = qs.filter(is_archived=False)

    return (
        qs
        .select_related("owner__profile", "metadata", "metadata__category")
        .prefetch_related("files", "contributors", "metadata__languages", "metadata__characteristics")
    )


def apply_ordering(qs, order_by):
    if order_by == "popular":
        qs = qs.annotate(popularity=F("view_count") + F("download_count"))
    return qs.order_by(ORDER_BY_MAP.get(order_by, "-created_at"))


def apply_common_filters(qs, params, user):
    """Filters shared between list_datasets and my_datasets."""

    file_type = params.get("file_type", "").strip()
    if file_type:
        qs = qs.filter(files__file_type__iexact=file_type)

    keyword = params.get("keyword", "").strip()
    if keyword:
        qs = qs.filter(metadata__keywords__word__icontains=keyword)

    language = params.get("language", "").strip()
    if language:
        qs = qs.filter(metadata__languages__name__icontains=language)

    sponsor = params.get("sponsor", "").strip()
    if sponsor:
        qs = qs.filter(metadata__sponsor_or_grant__icontains=sponsor)

    doi = params.get("doi", "").strip()
    if doi:
        qs = qs.filter(metadata__doi_citation__icontains=doi)

    owner = params.get("owner", "").strip()
    if owner:
        qs = qs.filter(
            Q(owner__username__icontains=owner) |
            Q(owner__email__icontains=owner) |
            Q(owner__profile__full_name__icontains=owner)
        )

    min_file_count = params.get("min_file_count", "").strip()
    max_file_count = params.get("max_file_count", "").strip()
    if min_file_count or max_file_count:
        qs = qs.annotate(search_file_count=Count("files", distinct=True))
        if min_file_count:
            qs = qs.filter(search_file_count__gte=_parse_positive_int(min_file_count, "min_file_count"))
        if max_file_count:
            qs = qs.filter(search_file_count__lte=_parse_positive_int(max_file_count, "max_file_count"))
    date_from = params.get("date_from", "").strip()
    date_to = params.get("date_to", "").strip()
    if date_from:
        qs = qs.filter(created_at__date__gte=_parse_date(date_from, "date_from"))
    if date_to:
        qs = qs.filter(created_at__date__lte=_parse_date(date_to, "date_to"))

    file_size = params.get("file_size", "").strip()
    if file_size and file_size in FILE_SIZE_MAP:
        size_min, size_max = FILE_SIZE_MAP[file_size]
        if size_min:
            qs = qs.filter(files__file_size__gte=size_min)
        if size_max:
            qs = qs.filter(files__file_size__lt=size_max)

    has_contributors = params.get("has_contributors", "").strip()
    if has_contributors == "true":
        qs = qs.filter(Exists(Contributor.objects.filter(dataset=OuterRef("pk"))))
    elif has_contributors == "false":
        qs = qs.exclude(Exists(Contributor.objects.filter(dataset=OuterRef("pk"))))

    bookmarked = params.get("bookmarked", "").strip()
    if bookmarked == "true":
        qs = qs.filter(Exists(Bookmark.objects.filter(dataset=OuterRef("pk"), user=user)))

    has_multiple_versions = params.get("has_multiple_versions", "").strip()
    if has_multiple_versions == "true":
        qs = qs.annotate(
            _published_release_count=Count(
                "releases",
                filter=Q(releases__status="published"),
            )
        ).filter(Q(version__gt=1) | Q(_published_release_count__gt=1))
    elif has_multiple_versions == "false":
        qs = qs.annotate(
            _published_release_count=Count(
                "releases",
                filter=Q(releases__status="published"),
            )
        ).filter(version=1, _published_release_count__lte=1)

    download_min = params.get("download_min", "").strip()
    download_max = params.get("download_max", "").strip()
    if download_min:
        qs = qs.filter(download_count__gte=_parse_positive_int(download_min, "download_min"))
    if download_max:
        qs = qs.filter(download_count__lte=_parse_positive_int(download_max, "download_max"))

    college_id = params.get("college", "").strip()
    coe_id = params.get("center_of_excellence", "").strip()

    if college_id:
        qs = qs.filter(owner__profile__college_id=_parse_uuid(college_id, "college"))
    if coe_id:
        qs = qs.filter(owner__profile__center_of_excellence_id=_parse_uuid(coe_id, "center_of_excellence"))

    return qs


def build_dataset_search_queryset(*, query, user=None, category_id=None,
                                   order_by=None, extra_params=None):
    base_qs = visible_datasets_queryset()
    extra_params = extra_params or {}
    profile = getattr(user, "profile", None)
    visibility = extra_params.get("visibility", "").strip()
    only_new = extra_params.get("only_new", "").strip()
    if only_new:
        try:
            window_days = int(only_new)
        except ValueError:
            raise InvalidFilterError("only_new must be a number of days, e.g. 7 or 30.")
        cutoff = timezone.now() - timedelta(days=window_days)
        base_qs = base_qs.filter(created_at__gte=cutoff)
    if visibility:
        base_qs = base_qs.filter(visibility=visibility)


    if category_id:
        base_qs = base_qs.filter(metadata__category_id=_parse_uuid(category_id, "category"))

    if query:
        search_query = SearchQuery(query, config="english")
        search_vector = (
            SearchVector("title", config="english") +
            SearchVector("metadata__description", config="english") +
            SearchVector("metadata__sponsor_or_grant", config="english") +
            SearchVector("metadata__category__name", config="english") +
            SearchVector("metadata__keywords__word", config="english")
        )
        base_qs = (
            base_qs.annotate(rank=SearchRank(search_vector, search_query))
            .filter(
                Q(title__icontains=query) |
                Q(metadata__description__icontains=query) |
                Q(metadata__sponsor_or_grant__icontains=query) |
                Q(metadata__category__name__icontains=query) |
                Q(metadata__keywords__word__icontains=query) |
                Q(rank__gt=0)
            )
        )

    base_qs = apply_common_filters(base_qs, extra_params, user)
    base_qs = base_qs.distinct()
    return apply_ordering(base_qs, order_by) if order_by else base_qs.order_by("-created_at")


DISCOVERY_MIN_PERSONALIZED_RESULTS = 5


def _dataset_recommendation_score(dataset):
    age_days = (timezone.now() - dataset.created_at).total_seconds() / 86400 if dataset.created_at else 0
    if age_days <= 7:
        recent_bonus = 60
    elif age_days <= 30:
        recent_bonus = 20
    else:
        recent_bonus = 0

    return (
        (dataset.download_count or 0) * 5
        + (dataset.view_count or 0) * 2
        + recent_bonus
    )


def _rank_recommendation_candidates(datasets):
    return sorted(
        datasets,
        key=lambda dataset: (
            _dataset_recommendation_score(dataset),
            dataset.download_count or 0,
            dataset.view_count or 0,
            dataset.created_at,
        ),
        reverse=True,
    )


def _file_stats_by_dataset(datasets):
    """One query for file count + total size across all given datasets,
    instead of querying per-dataset (N+1)."""
    ids = [d.id for d in datasets]
    rows = (
        DatasetFile.objects.filter(dataset_id__in=ids)
        .values("dataset_id").annotate(file_count=Count("id"), total_size=Sum("file_size"))
    )
    return {row["dataset_id"]: row for row in rows}


def _serialize_feed_item(dataset, file_stats):
    stats = file_stats.get(dataset.id, {})
    return {
        "id": dataset.id, "title": dataset.title,
        "view_count": dataset.view_count, "download_count": dataset.download_count,
        "created_at": dataset.created_at, "thumbnail_key": dataset.thumbnail_key,
        "file_count": stats.get("file_count", 0), "total_size_bytes": stats.get("total_size") or 0,
    }


def build_discovery_feed(user, limit=20):
    profile = getattr(user, "profile", None)
    interest_category_ids = list(profile.interests.values_list("id", flat=True)) if profile else []

    visible = visible_datasets_queryset().exclude(owner=user)
    trending = _rank_recommendation_candidates(list(visible))

    if not interest_category_ids:
        results = trending[:limit]
        file_stats = _file_stats_by_dataset(results)
        return {"feed_type": "discovery", "results": [_serialize_feed_item(d, file_stats) for d in results]}

    personalized = _rank_recommendation_candidates(list(visible.filter(metadata__category_id__in=interest_category_ids)))
    personalized_count = len(personalized)

    if personalized_count < DISCOVERY_MIN_PERSONALIZED_RESULTS:
        seen_ids = set()
        blended = []
        for d in personalized + trending:
            if d.id not in seen_ids:
                seen_ids.add(d.id)
                blended.append(d)

        results = blended[:limit]
        file_stats = _file_stats_by_dataset(results)
        return {"feed_type": "blended_fallback", "results": [_serialize_feed_item(d, file_stats) for d in results]}

    personalized_share = limit if len(interest_category_ids) >= 3 else max(1, limit // 2)
    personalized_slice = personalized[:personalized_share]
    discovery_fill = [d for d in trending if d.id not in {p.id for p in personalized_slice}]
    combined = personalized_slice + discovery_fill[: limit - len(personalized_slice)]
    file_stats = _file_stats_by_dataset(combined)

    return {
        "feed_type": "personalized" if len(interest_category_ids) >= 3 else "partially_personalized",
        "results": [_serialize_feed_item(d, file_stats) for d in combined],
    }



