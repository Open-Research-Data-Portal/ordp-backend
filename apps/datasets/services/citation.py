"""Dataset citation formatter (APA, IEEE, BibTeX, RIS) with ORDP PID fallback."""

import re
from django.conf import settings

from apps.datasets.licensing import get_dataset_license_context
from apps.datasets.models import DatasetRelease, ResourceIdentifier


PUBLISHER_NAME = "AASTU Open Research Data Portal (ORDP)"


def _format_apa_author(name: str) -> str:
    parts = [p for p in (name or "").strip().split() if p]
    if not parts:
        return "Unknown Author"
    if len(parts) == 1:
        return parts[0]
    last = parts[-1]
    initials = " ".join(f"{p[0].upper()}." for p in parts[:-1])
    return f"{last}, {initials}"


def _format_ieee_author(name: str) -> str:
    parts = [p for p in (name or "").strip().split() if p]
    if not parts:
        return "Unknown Author"
    if len(parts) == 1:
        return parts[0]
    initials = " ".join(f"{p[0].upper()}." for p in parts[:-1])
    return f"{initials} {parts[-1]}"


def _join_apa_authors(names):
    formatted = [_format_apa_author(n) for n in names if (n or "").strip()]
    if not formatted:
        return "AASTU Researcher"
    if len(formatted) == 1:
        return formatted[0]
    if len(formatted) == 2:
        return f"{formatted[0]}, & {formatted[1]}"
    return ", ".join(formatted[:-1]) + f", & {formatted[-1]}"


def _join_ieee_authors(names):
    formatted = [_format_ieee_author(n) for n in names if (n or "").strip()]
    if not formatted:
        return "AASTU Researcher"
    if len(formatted) == 1:
        return formatted[0]
    if len(formatted) == 2:
        return f"{formatted[0]} and {formatted[1]}"
    return ", ".join(formatted[:-1]) + f", and {formatted[-1]}"


def _resolve_authors(dataset, release=None):
    authors = []
    meta = getattr(release, "metadata_snapshot", None) if release is not None else None
    if isinstance(meta, dict) and meta:
        creator = meta.get("creator") or {}
        if creator.get("name"):
            authors.append(creator["name"].strip())
        for contrib in meta.get("contributors") or []:
            cname = (contrib.get("name") or "").strip()
            if cname and cname not in authors:
                authors.append(cname)

    if not authors:
        owner = getattr(dataset, "owner", None)
        profile = getattr(owner, "profile", None) if owner else None
        owner_name = (getattr(profile, "full_name", "") or "").strip()
        if not owner_name and owner:
            owner_name = owner.get_full_name() or owner.username or ""
        if owner_name:
            authors.append(owner_name)
        for contrib in dataset.contributors.select_related("user__profile").order_by("order", "id"):
            cname = (contrib.name or "").strip()
            if not cname and contrib.user_id:
                cprof = getattr(contrib.user, "profile", None)
                cname = (getattr(cprof, "full_name", "") or contrib.user.username or "").strip()
            if cname and cname not in authors:
                authors.append(cname)

    return authors or ["AASTU Researcher"]


def _resolve_identifier(dataset, release=None):
    from apps.datasets.pid_views import _registered_doi, _resolver_url

    doi_obj = _registered_doi(dataset=dataset, release=release)
    if doi_obj is not None:
        doi_val = doi_obj.identifier_value
        return {
            "identifier": doi_val,
            "identifier_type": "doi",
            "url": doi_obj.official_doi_link or f"https://doi.org/{doi_val}",
            "doi": doi_val,
            "ordp_pid": None,
            "is_doi_fallback": False,
        }

    # Fallback to ORDP-owned persistent identifier (release first, then concept)
    pid_obj = None
    if release is not None:
        pid_obj = ResourceIdentifier.objects.filter(
            scheme=ResourceIdentifier.Scheme.ORDP,
            role=ResourceIdentifier.Role.VERSION,
            release=release,
        ).first()
    if pid_obj is None:
        pid_obj = ResourceIdentifier.objects.filter(
            scheme=ResourceIdentifier.Scheme.ORDP,
            role=ResourceIdentifier.Role.CONCEPT,
            dataset=dataset,
        ).first()

    if pid_obj is not None:
        resolved = _resolver_url(pid_obj)
        if resolved and resolved.startswith("/"):
            base = (
                getattr(settings, "ORDP_PUBLIC_BASE_URL", "")
                or getattr(settings, "FRONTEND_URL", "")
            ).rstrip("/")
            if base:
                resolved = f"{base}{resolved}"
        return {
            "identifier": pid_obj.identifier_value,
            "identifier_type": "ordp_pid",
            "url": resolved or f"/id/{pid_obj.identifier_value}",
            "doi": None,
            "ordp_pid": pid_obj.identifier_value,
            "is_doi_fallback": True,
        }

    frontend_base = getattr(settings, "FRONTEND_URL", "").rstrip("/")
    fallback_url = f"{frontend_base}/datasets/{dataset.id}" if frontend_base else f"/datasets/{dataset.id}"
    return {
        "identifier": str(dataset.id),
        "identifier_type": "url",
        "url": fallback_url,
        "doi": None,
        "ordp_pid": None,
        "is_doi_fallback": True,
    }


def _bibtex_key(authors, year, title):
    first_author = re.sub(r"[^a-zA-Z0-9]", "", (authors[0].split()[-1] if authors else "ordp")).lower() or "ordp"
    first_word = re.sub(r"[^a-zA-Z0-9]", "", (title.split()[0] if title else "dataset")).lower() or "dataset"
    return f"{first_author}{year}{first_word}"


def build_dataset_citation(dataset, release=None):
    """Build structured citation payload and formatted strings (APA, IEEE, BibTeX, RIS)."""
    if release is None:
        release = getattr(dataset, "published_release", None) or (
            dataset.releases.filter(status=DatasetRelease.Status.PUBLISHED)
            .order_by("-published_at", "-created_at")
            .first()
        )

    cit_snap = getattr(release, "citation_snapshot", None) if release is not None else None
    meta_snap = getattr(release, "metadata_snapshot", None) if release is not None else None

    title = (
        (cit_snap.get("title") if isinstance(cit_snap, dict) else None)
        or (meta_snap.get("title") if isinstance(meta_snap, dict) else None)
        or dataset.title
        or "Untitled Dataset"
    ).strip()

    dt = (release.published_at if release and release.published_at else dataset.created_at)
    year = dt.year if dt else 2026
    version = release.version if release is not None else f"{getattr(dataset, 'version', 1)}.0.0"

    authors = _resolve_authors(dataset, release=release)
    id_info = _resolve_identifier(dataset, release=release)
    license_ctx = get_dataset_license_context(dataset, release=release)
    url = id_info["url"]

    apa = (
        f"{_join_apa_authors(authors)} ({year}). "
        f"{title} (Version {version}) [Data set]. "
        f"{PUBLISHER_NAME}. {url}"
    )

    ieee = (
        f'{_join_ieee_authors(authors)}, "{title}," Version {version}, '
        f"{PUBLISHER_NAME}, {year}. [Online]. Available: {url}"
    )

    bib_key = _bibtex_key(authors, year, title)
    bib_authors = " and ".join(authors)
    bib_lines = [
        f"@dataset{{{bib_key},",
        f"  author    = {{{bib_authors}}},",
        f"  title     = {{{title}}},",
        f"  year      = {{{year}}},",
        f"  version   = {{{version}}},",
        f"  publisher = {{{PUBLISHER_NAME}}},",
    ]
    if id_info["doi"]:
        bib_lines.append(f"  doi       = {{{id_info['doi']}}},")
    bib_lines.append(f"  url       = {{{url}}},")
    bib_lines.append(f"  note      = {{License: {license_ctx['name']}}}")
    bib_lines.append("}")
    bibtex = "\n".join(bib_lines)

    ris_lines = [
        "TY  - DATA",
        f"TI  - {title}",
    ]
    for author in authors:
        ris_lines.append(f"AU  - {author}")
    ris_lines.extend([
        f"PY  - {year}",
        f"PB  - {PUBLISHER_NAME}",
        f"VL  - {version}",
    ])
    if id_info["doi"]:
        ris_lines.append(f"DO  - {id_info['doi']}")
    ris_lines.extend([
        f"UR  - {url}",
        f"N1  - License: {license_ctx['name']} ({license_ctx['key']})",
        "ER  - ",
    ])
    ris = "\n".join(ris_lines)

    return {
        "dataset_id": str(dataset.id),
        "release_id": str(release.id) if release is not None else None,
        "version": version,
        "title": title,
        "year": year,
        "authors": authors,
        "publisher": PUBLISHER_NAME,
        **id_info,
        "license": license_ctx,
        "formats": {
            "apa": apa,
            "ieee": ieee,
            "bibtex": bibtex,
            "ris": ris,
        },
    }


def render_citation_export(citation_payload, fmt: str):
    """Return (content_str, filename, content_type) for a requested citation format."""
    norm = (fmt or "txt").strip().lower()
    formats = citation_payload["formats"]
    lic = citation_payload["license"]

    if norm in {"bib", "bibtex"}:
        return formats["bibtex"] + "\n", "CITATION.bib", "application/x-bibtex; charset=utf-8"
    if norm == "ris":
        return formats["ris"] + "\n", "CITATION.ris", "application/x-research-info-systems; charset=utf-8"
    if norm == "apa":
        return formats["apa"] + "\n", "CITATION-APA.txt", "text/plain; charset=utf-8"
    if norm == "ieee":
        return formats["ieee"] + "\n", "CITATION-IEEE.txt", "text/plain; charset=utf-8"

    # Default combined CITATION.txt for downloaded packages
    lines = [
        f"Title: {citation_payload['title']}",
        f"Version: {citation_payload['version']}",
        f"Identifier ({citation_payload['identifier_type']}): {citation_payload['identifier']}",
        f"URL: {citation_payload['url']}",
        f"License: {lic['name']} ({lic['key']})",
        f"Credit Requirement: {lic['credit_requirement']}",
        "",
        "APA Citation:",
        formats["apa"],
        "",
        "IEEE Citation:",
        formats["ieee"],
        "",
        "BibTeX:",
        formats["bibtex"],
        "",
    ]
    if lic.get("custom_terms"):
        lines.extend([
            "Custom License Terms:",
            lic["custom_terms"],
            "",
        ])
    return "\n".join(lines), "CITATION.txt", "text/plain; charset=utf-8"
