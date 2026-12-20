"""Deterministic classification and review routing for complete V2 proposals."""
from dataclasses import dataclass
import re

from apps.datasets.models import ChangeType
from apps.datasets.services.publication import materialize_proposed_metadata


@dataclass(frozen=True)
class ProposalClassification:
    minimum_change_type: str
    changed_metadata_paths: tuple[str, ...]
    added_file_ids: tuple[str, ...]
    removed_file_ids: tuple[str, ...]
    replaced_file_ids: tuple[str, ...]
    review_required: bool
    review_bypass_reason: str = ""


MAJOR_EXACT_PATHS = {
    "title", "creator.name",
}
MINOR_PATHS = {
    "keywords", "languages", "characteristics", "resources.related_resources",
}
FORMAT_ONLY_AUTO_PATHS = {"description", "citation.citation_notes"}

# A sentinel is required because dict.get() collapses a missing key and an
# explicitly stored JSON null into the same Python value.
_MISSING = object()


def _flatten(value, prefix=""):
    if isinstance(value, dict):
        result = {}
        for key in sorted(value):
            path = f"{prefix}.{key}" if prefix else key
            result.update(_flatten(value[key], path))
        return result
    return {prefix: value}


def _word_sequence(value):
    if not isinstance(value, str):
        return None
    return tuple(re.findall(r"[\w]+", value.casefold(), flags=re.UNICODE))


def _extract_contributor_names(value):
    if not isinstance(value, list):
        return set()
    names = set()
    for item in value:
        if isinstance(item, dict):
            name = (item.get("name") or "").strip().casefold()
            if name:
                names.add(name)
        elif isinstance(item, str) and item.strip():
            names.add(item.strip().casefold())
    return names


def _rank_metadata_change(path, old, new):
    """
    Classify metadata path changes into SemVer severity ranks:
    0 = PATCH, 1 = MINOR, 2 = MAJOR
    """
    # 1. Creator affiliation correction -> PATCH
    if path == "creator.affiliation":
        return 0

    # 2. Contributors
    if path == "contributors" or path.startswith("contributors"):
        old_names = _extract_contributor_names(old)
        new_names = _extract_contributor_names(new)
        # Removing a credited contributor -> MAJOR
        if old_names - new_names:
            return 2
        # Adding a contributor -> MINOR
        if new_names - old_names:
            return 1
        # Same contributors, only affiliation / order changed -> PATCH
        return 0

    # 3. Funding & Sponsorship
    if path in ("citation.sponsor_or_grant", "sponsor_or_grant"):
        old_str = (old or "").strip() if isinstance(old, str) else ""
        new_str = (new or "").strip() if isinstance(new, str) else ""
        if not old_str and new_str:
            return 1  # Adding funding acknowledgment -> MINOR
        if old_str and new_str:
            return 0  # Funding acknowledgment correction -> PATCH
        if old_str and not new_str:
            return 2  # Removing funding acknowledgment -> MAJOR
        return 0

    # 4. Collaborators text
    if path in ("citation.collaborators_text", "collaborators_text"):
        old_str = (old or "").strip() if isinstance(old, str) else ""
        new_str = (new or "").strip() if isinstance(new, str) else ""
        if not old_str and new_str:
            return 1  # Adding collaborators -> MINOR
        if old_str and new_str:
            return 0  # Correcting collaborators -> PATCH
        if old_str and not new_str:
            return 2  # Removing collaborators -> MAJOR
        return 0

    # 5. Scientific methodology -> always MAJOR
    if path.startswith("methodology.") or path == "methodology":
        return 2

    # 6. Title, Category, Creator name, Coverage -> MAJOR
    if path in MAJOR_EXACT_PATHS or path.startswith("category") or path.startswith("coverage"):
        return 2

    # 7. Minor paths: keywords, languages, characteristics, related resources
    if path in MINOR_PATHS:
        if isinstance(old, list) and isinstance(new, list):
            old_set, new_set = set(old), set(new)
            if old_set < new_set:
                return 1  # Additions only -> MINOR
            if old_set != new_set:
                return 2  # Removals or changes -> MAJOR
            return 0
        if path == "resources.related_resources" and isinstance(old, str) and isinstance(new, str):
            old_items = {x.strip() for x in re.split(r"[;\n]", old) if x.strip()}
            new_items = {x.strip() for x in re.split(r"[;\n]", new) if x.strip()}
            if old_items < new_items:
                return 1
            if old_items != new_items:
                return 2
            return 0
        return 1

    # 8. Description & citation notes -> PATCH
    if path in ("description", "citation.citation_notes"):
        return 0

    # Default unknown or newly introduced metadata paths: conservative MAJOR
    return 2


def classify_proposal(proposal):
    """Classify every metadata and manifest change and decide review routing."""
    base = proposal.base_release
    before = _flatten(base.metadata_snapshot)
    after_snapshot = materialize_proposed_metadata(base.metadata_snapshot, proposal.proposed_metadata)
    after = _flatten(after_snapshot)
    changed_paths = tuple(sorted(
        path for path in set(before) | set(after)
        if before.get(path, _MISSING) != after.get(path, _MISSING)
    ))

    base_files = {str(x.logical_file_id): str(x.stored_object_id) for x in base.files.all()}
    proposed_files = {str(x.logical_file_id): str(x.stored_object_id) for x in proposal.files.all()}
    base_ids, proposed_ids = set(base_files), set(proposed_files)
    removed = tuple(sorted(base_ids - proposed_ids))
    added = tuple(sorted(proposed_ids - base_ids))
    replaced = tuple(sorted(k for k in base_ids & proposed_ids if base_files[k] != proposed_files[k]))

    ranks = [
        _rank_metadata_change(path, before.get(path, _MISSING), after.get(path, _MISSING))
        for path in changed_paths
    ]
    if removed:
        ranks.append(2)  # File removal is MAJOR
    if replaced:
        # File replacement considers scientific meaning:
        # If declared as PATCH by submitter (meaning-preserving data fix), rank 0.
        # Otherwise, defaults to MAJOR (rank 2, scientific schema/meaning changed).
        if proposal.declared_change_type == ChangeType.PATCH:
            ranks.append(0)
        else:
            ranks.append(2)
    if added:
        ranks.append(1)  # File addition is MINOR
    rank = max(ranks, default=0)
    minimum = (ChangeType.PATCH, ChangeType.MINOR, ChangeType.MAJOR)[rank]

    if not changed_paths and not added and not removed and not replaced:
        raise ValueError("This proposal contains no changes; a no-op release cannot be published.")

    # Files and substantive/unknown metadata always require review.
    review_required = True
    bypass_reason = ""
    if not added and not removed and not replaced and changed_paths:
        if all(path in FORMAT_ONLY_AUTO_PATHS for path in changed_paths):
            format_only = True
            for path in changed_paths:
                old_words = _word_sequence(before.get(path, _MISSING))
                new_words = _word_sequence(after.get(path, _MISSING))
                if old_words is None or new_words is None or old_words != new_words:
                    format_only = False
                    break
            declared_rank = ChangeType.rank(proposal.declared_change_type) if proposal.declared_change_type else 0
            if format_only and minimum == ChangeType.PATCH and declared_rank == 0:
                review_required = False
                bypass_reason = "formatting_only_descriptive_patch"

    return ProposalClassification(
        minimum_change_type=minimum,
        changed_metadata_paths=changed_paths,
        added_file_ids=added,
        removed_file_ids=removed,
        replaced_file_ids=replaced,
        review_required=review_required,
        review_bypass_reason=bypass_reason,
    )


def classify_proposal_changes(proposal):
    """Backward-compatible API returning only the minimum SemVer severity."""
    return classify_proposal(proposal).minimum_change_type
