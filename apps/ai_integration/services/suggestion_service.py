import logging
import os
import tempfile
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import ActivityLog
from apps.ai_integration.models import FileAnalysis, MetadataSuggestion
from apps.datasets.models import Dataset, DatasetProposal, StoredObject
from apps.datasets.services.storage import presigned_download_url
from apps.metadata.models import Category
from ai_worker.extractors.evidence import build_evidence, combine_multi_file_evidence
from ai_worker.llm.adapter import OllamaAdapter

logger = logging.getLogger(__name__)


def _resolve_target_entities(target_id: str):
    """Resolve target_id to dataset, proposal, primary stored_object, and all stored_objects."""
    dataset = None
    proposal = None
    stored_object = None
    all_stored_objects: List[StoredObject] = []

    # 1. Try Dataset primary key
    dataset = Dataset.objects.filter(pk=target_id).first()
    if dataset:
        all_stored_objects = list(StoredObject.objects.filter(dataset=dataset).order_by("-created_at"))
        stored_object = all_stored_objects[0] if all_stored_objects else None
        proposal = DatasetProposal.objects.filter(dataset=dataset).order_by("-created_at").first()
        return dataset, proposal, stored_object, all_stored_objects

    # 2. Try DatasetProposal primary key
    proposal = DatasetProposal.objects.filter(pk=target_id).select_related("dataset").first()
    if proposal:
        dataset = proposal.dataset
        prop_files = list(proposal.files.select_related("stored_object").order_by("-created_at"))
        all_stored_objects = [pf.stored_object for pf in prop_files if pf.stored_object]
        if not all_stored_objects and dataset:
            all_stored_objects = list(StoredObject.objects.filter(dataset=dataset).order_by("-created_at"))
        stored_object = all_stored_objects[0] if all_stored_objects else None
        return dataset, proposal, stored_object, all_stored_objects

    # 3. Try StoredObject primary key
    stored_object = StoredObject.objects.filter(pk=target_id).select_related("dataset").first()
    if stored_object:
        dataset = stored_object.dataset
        proposal = DatasetProposal.objects.filter(dataset=dataset).order_by("-created_at").first()
        all_stored_objects = [stored_object]
        return dataset, proposal, stored_object, all_stored_objects

    return None, None, None, []


def _get_local_file_path(stored_object: StoredObject) -> Tuple[str, bool]:
    """Return local path to stored object, checking media cache first, or downloading.

    Returns:
        (local_path, needs_cleanup_bool)
    """
    cache_path = os.path.join(settings.BASE_DIR, "media", "storage", stored_object.storage_key)
    if os.path.exists(cache_path):
        return cache_path, False

    alt_cache = os.path.join(settings.BASE_DIR, "config", "media", "storage", stored_object.storage_key)
    if os.path.exists(alt_cache):
        return alt_cache, False

    # Download via presigned URL or direct requests
    url = presigned_download_url(stored_object.storage_key, expires_seconds=600)
    fd, temp_dest = tempfile.mkstemp(prefix="ordp_ev_")
    os.close(fd)

    import requests

    resp = requests.get(url, stream=True, timeout=30)
    resp.raise_for_status()
    with open(temp_dest, "wb") as f:
        for chunk in resp.iter_content(chunk_size=65536):
            if chunk:
                f.write(chunk)
    return temp_dest, True


def run_metadata_suggestion_pipeline(target_id: str, actor_id: Optional[int] = None) -> List[MetadataSuggestion]:
    """Run full metadata suggestion pipeline combining plain-code extractors and Ollama LLM."""
    dataset, proposal, primary_so, all_sos = _resolve_target_entities(target_id)
    if not primary_so and not all_sos:
        logger.warning("No StoredObject found for target_id=%s. Cannot generate metadata suggestions.", target_id)
        cache.set(f"metadata_suggestion_job_{target_id}", "done", timeout=300)
        return []

    temp_files_to_clean: List[str] = []

    try:
        # 1. Build evidence for each file in the proposal/dataset
        files_evidence: List[Dict[str, Any]] = []

        for so in all_sos:
            try:
                local_path, needs_cleanup = _get_local_file_path(so)
                if needs_cleanup:
                    temp_files_to_clean.append(local_path)

                analysis = FileAnalysis.objects.filter(stored_object=so).first()
                level = analysis.level if analysis else None

                ext = os.path.splitext(so.original_filename)[1].lower()
                if not level:
                    if ext in {".csv", ".tsv", ".tab", ".xlsx", ".xls", ".parquet", ".json"}:
                        level = "A"
                    elif ext in {".pdf", ".docx", ".doc", ".txt", ".md"} or "readme" in so.original_filename.lower():
                        level = "B1"
                    else:
                        level = "C"

                ev = build_evidence(
                    file_path=local_path,
                    filename=so.original_filename,
                    level=level,
                )
                files_evidence.append(ev)
            except Exception as file_err:
                logger.warning("Error extracting evidence for file %s: %s", so.original_filename, file_err)

        if not files_evidence:
            cache.set(f"metadata_suggestion_job_{target_id}", "done", timeout=300)
            return []

        # 2. Combine multi-file evidence (README / data dictionary first)
        combined_evidence = combine_multi_file_evidence(files_evidence)

        suggestions_to_save: List[Dict[str, Any]] = []

        # A. Plain-code Suggestions (Deterministic Rules, No LLM)
        # --------------------------------------------------------
        # A1. data_format
        data_formats = combined_evidence.get("data_formats") or []
        if data_formats:
            df_ev_dict = combined_evidence.get("data_formats_evidence") or {}
            df_ev_text = "; ".join(df_ev_dict.values()) if df_ev_dict else "detected from file extension(s)"
            suggestions_to_save.append({
                "field_name": "data_format",
                "value": data_formats,
                "source": MetadataSuggestion.Source.RULE,
                "evidence": df_ev_text,
            })

        # A2. dataset_characteristics
        characteristics = combined_evidence.get("characteristics") or []
        if characteristics:
            char_ev_dict = combined_evidence.get("characteristics_evidence") or {}
            char_ev_text = "; ".join(char_ev_dict.values()) if char_ev_dict else "derived from data structure"
            suggestions_to_save.append({
                "field_name": "dataset_characteristics",
                "value": characteristics,
                "source": MetadataSuggestion.Source.RULE,
                "evidence": char_ev_text,
            })

        # A3. temporal_coverage (>90% parse threshold)
        temporal_cov = combined_evidence.get("temporal_coverage")
        if temporal_cov:
            suggestions_to_save.append({
                "field_name": "temporal_coverage",
                "value": temporal_cov,
                "source": MetadataSuggestion.Source.RULE,
                "evidence": combined_evidence.get("temporal_coverage_evidence") or "from parsed date column",
            })

        # A4. geographic_coverage (distinct values max 10)
        geographic_cov = combined_evidence.get("geographic_coverage")
        if geographic_cov:
            suggestions_to_save.append({
                "field_name": "geographic_coverage",
                "value": geographic_cov,
                "source": MetadataSuggestion.Source.RULE,
                "evidence": combined_evidence.get("geographic_coverage_evidence") or "from detected location column",
            })

        # A5. sensitive_data_hint (Notice: NEVER fills sensitive_data_disclosure, hint only)
        sensitive_cols = combined_evidence.get("sensitive_columns_detected") or []
        if sensitive_cols:
            suggestions_to_save.append({
                "field_name": "sensitive_data_hint",
                "value": sensitive_cols,
                "source": MetadataSuggestion.Source.RULE,
                "evidence": f"Potential personal identifier columns: {', '.join(sensitive_cols[:5])}",
            })

        # B. LLM Suggestions (Ollama qwen2.5:3b)
        # ----------------------------------------
        primary_level = combined_evidence.get("level", "A")
        # Query LLM for Class A and B1
        if primary_level in {"A", "B1"}:
            fallback_title = (dataset.title if dataset else "") or os.path.splitext(primary_so.original_filename)[0]

            # Fetch existing approved categories from DB
            approved_cats = list(Category.objects.filter(status=Category.Status.APPROVED).values_list("name", flat=True))

            adapter = OllamaAdapter()
            llm_result = adapter.generate_metadata_suggestions(
                evidence=combined_evidence,
                fallback_title=fallback_title,
                available_categories=approved_cats,
            )

            llm_evidence = llm_result.get("evidence") or {}

            # Core fields
            for f_name in ("title", "description", "keywords", "language"):
                val = llm_result.get(f_name)
                if val:
                    suggestions_to_save.append({
                        "field_name": f_name,
                        "value": val,
                        "source": MetadataSuggestion.Source.AI,
                        "evidence": llm_evidence.get(f_name, "synthesized from data structure"),
                    })

            # Extended fields (instances_represent, data_collection, preprocessing)
            inst_rep = llm_result.get("instances_represent")
            if inst_rep and inst_rep.strip().lower() != "unknown":
                suggestions_to_save.append({
                    "field_name": "instances_represent",
                    "value": inst_rep.strip(),
                    "source": MetadataSuggestion.Source.AI,
                    "evidence": llm_evidence.get("instances_represent", "inferred from dataset record structure"),
                })

            data_coll = llm_result.get("data_collection")
            if data_coll and data_coll.strip().lower() != "unknown":
                suggestions_to_save.append({
                    "field_name": "data_collection",
                    "value": data_coll.strip(),
                    "source": MetadataSuggestion.Source.AI,
                    "evidence": llm_evidence.get("data_collection", "extracted from documentation/notes"),
                })

            prep = llm_result.get("preprocessing")
            if prep and prep.strip().lower() != "unknown":
                suggestions_to_save.append({
                    "field_name": "preprocessing",
                    "value": prep.strip(),
                    "source": MetadataSuggestion.Source.AI,
                    "evidence": llm_evidence.get("preprocessing", "extracted from documentation/notes"),
                })

            # Category (choose only from approved list, never "General Research")
            cat_name = llm_result.get("category")
            if cat_name and cat_name.strip().lower() not in ("unknown", "general research"):
                # Verify exact case match or resolve category
                matched_cat = Category.objects.filter(name__iexact=cat_name.strip(), status=Category.Status.APPROVED).first()
                if matched_cat:
                    suggestions_to_save.append({
                        "field_name": "category",
                        "value": {
                            "id": str(matched_cat.id),
                            "name": matched_cat.name,
                        },
                        "source": MetadataSuggestion.Source.AI,
                        "evidence": llm_evidence.get("category", f"matched with platform category '{matched_cat.name}'"),
                    })

            # Academic Subject
            acad_sub = llm_result.get("academic_subject")
            if acad_sub and acad_sub.strip().lower() != "unknown":
                suggestions_to_save.append({
                    "field_name": "academic_subject",
                    "value": acad_sub.strip(),
                    "source": MetadataSuggestion.Source.AI,
                    "evidence": llm_evidence.get("academic_subject", "classified from domain scope"),
                })

        # 3. Persist all suggestions atomically
        suggestions_created: List[MetadataSuggestion] = []
        with transaction.atomic():
            for item in suggestions_to_save:
                val = item["value"]
                if val is None or (isinstance(val, str) and not val.strip()) or (isinstance(val, list) and not val):
                    continue

                suggestion, _ = MetadataSuggestion.objects.update_or_create(
                    dataset=dataset,
                    proposal=proposal,
                    field_name=item["field_name"],
                    defaults={
                        "stored_object": primary_so,
                        "suggested_value": val,
                        "source": item["source"],
                        "evidence": str(item["evidence"]),
                        "status": MetadataSuggestion.Status.PENDING,
                    },
                )
                suggestions_created.append(suggestion)

        ActivityLog.log(
            user=None,
            action="metadata_suggestions_generated",
            target_object=f"Dataset:{dataset.id if dataset else target_id}",
            ip_address="127.0.0.1",
            extra={
                "fields": [s.field_name for s in suggestions_created],
                "level": primary_level,
                "file": primary_so.original_filename if primary_so else "multi-file",
            },
        )
        logger.info(
            "Created %d metadata suggestions for target %s (level=%s)",
            len(suggestions_created),
            target_id,
            primary_level,
        )
        cache.set(f"metadata_suggestion_job_{target_id}", "done", timeout=300)
        return suggestions_created

    except Exception as exc:
        logger.exception("Error running metadata suggestion pipeline for %s: %s", target_id, exc)
        cache.set(f"metadata_suggestion_job_{target_id}", "failed", timeout=300)
        return []

    finally:
        for p in temp_files_to_clean:
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def enqueue_metadata_suggestion_job(target_id: str, user=None) -> None:
    """Launch the suggestion pipeline in a non-blocking background thread."""
    cache.set(f"metadata_suggestion_job_{target_id}", "processing", timeout=300)
    actor_id = getattr(user, "id", None)
    thread = threading.Thread(
        target=run_metadata_suggestion_pipeline,
        args=(target_id, actor_id),
        daemon=True,
    )
    thread.start()


def get_suggestions(target_id: str) -> List[MetadataSuggestion]:
    """Retrieve all metadata suggestions for a dataset, proposal, or stored object."""
    dataset, proposal, stored_object, _ = _resolve_target_entities(target_id)
    from django.db.models import Q

    query = Q()
    if dataset:
        query |= Q(dataset=dataset)
    if proposal:
        query |= Q(proposal=proposal)
    if stored_object:
        query |= Q(stored_object=stored_object)

    if not query:
        return []
    return list(MetadataSuggestion.objects.filter(query).order_by("created_at"))


def decide_suggestion(
    target_id: str,
    field_or_id: str,
    action: str,
    user=None,
    edited_value: Any = None,
) -> Optional[MetadataSuggestion]:
    """Accept, edit, or reject a metadata suggestion."""
    dataset, proposal, stored_object, _ = _resolve_target_entities(target_id)
    from django.db.models import Q

    query = Q()
    if dataset:
        query |= Q(dataset=dataset)
    if proposal:
        query |= Q(proposal=proposal)
    if stored_object:
        query |= Q(stored_object=stored_object)

    suggestion = None
    try:
        import uuid

        val_uuid = uuid.UUID(str(field_or_id))
        suggestion = MetadataSuggestion.objects.filter(pk=val_uuid).first()
    except (ValueError, AttributeError):
        pass

    if not suggestion:
        suggestion = MetadataSuggestion.objects.filter(query, field_name=field_or_id).first()

    if not suggestion:
        return None

    if action == "accept":
        suggestion.status = MetadataSuggestion.Status.ACCEPTED
        suggestion.decided_by = user if user and user.is_authenticated else None
        suggestion.decided_at = timezone.now()
        suggestion.save(update_fields=["status", "decided_by", "decided_at", "updated_at"])
    elif action == "reject":
        suggestion.status = MetadataSuggestion.Status.REJECTED
        suggestion.decided_by = user if user and user.is_authenticated else None
        suggestion.decided_at = timezone.now()
        suggestion.save(update_fields=["status", "decided_by", "decided_at", "updated_at"])
    elif action == "edit":
        suggestion.status = MetadataSuggestion.Status.EDITED
        if edited_value is not None:
            suggestion.suggested_value = edited_value
        suggestion.decided_by = user if user and user.is_authenticated else None
        suggestion.decided_at = timezone.now()
        suggestion.save(update_fields=["status", "suggested_value", "decided_by", "decided_at", "updated_at"])
    else:
        raise ValueError(f"Invalid decision action '{action}'. Expected 'accept', 'edit', or 'reject'.")

    return suggestion
