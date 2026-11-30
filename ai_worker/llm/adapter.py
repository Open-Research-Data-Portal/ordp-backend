import json
import logging
import re
import requests
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger(__name__)

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen2.5:3b"
DEFAULT_TEMPERATURE = 0.2

STANDARD_CATEGORIES = [
    "ai",
    "Uncategorized",
    "Math",
    "Cloude",
    "Agriculture",
    "Health & Medicine",
    "Computer Science",
    "Economics",
    "Engineering",
    "Environmental Science",
    "Social Sciences",
    "Biology",
    "Physics",
    "Chemistry",
]

STANDARD_SUBJECTS = [
    "Computer Science",
    "Medicine & Health Sciences",
    "Agricultural Sciences",
    "Engineering & Technology",
    "Natural Sciences",
    "Social Sciences & Humanities",
    "Business & Economics",
]

METADATA_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "description": {"type": "string"},
        "keywords": {
            "type": "array",
            "items": {"type": "string"},
        },
        "language": {"type": "string"},
        "instances_represent": {"type": "string"},
        "data_collection": {"type": "string"},
        "preprocessing": {"type": "string"},
        "category": {"type": "string"},
        "academic_subject": {"type": "string"},
        "evidence": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "description": {"type": "string"},
                "keywords": {"type": "string"},
                "instances_represent": {"type": "string"},
                "data_collection": {"type": "string"},
                "preprocessing": {"type": "string"},
                "category": {"type": "string"},
                "academic_subject": {"type": "string"},
            },
        },
    },
    "required": ["title", "description", "keywords"],
}


class OllamaAdapter:
    """Ollama language model adapter for metadata suggestion generation.

    Configured for qwen2.5:3b with temperature 0.2, JSON schema enforcement,
    retrying twice on failure or invalid schema, and falling back to safe empty defaults.
    """

    def __init__(
        self,
        base_url: str = DEFAULT_OLLAMA_URL,
        model: str = DEFAULT_MODEL,
        temperature: float = DEFAULT_TEMPERATURE,
        timeout_seconds: int = 45,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.temperature = temperature
        self.timeout_seconds = timeout_seconds

    def _build_prompt(
        self,
        evidence: Dict[str, Any],
        fallback_title: str = "",
        available_categories: Optional[List[str]] = None,
        available_subjects: Optional[List[str]] = None,
    ) -> str:
        cats = available_categories or STANDARD_CATEGORIES
        subs = available_subjects or STANDARD_SUBJECTS

        # Extract columns for explicit grounding
        col_names = evidence.get("column_names", [])
        col_str = ", ".join(col_names[:30]) if col_names else "none"

        evidence_copy = dict(evidence)
        # Avoid prompt explosion with massive raw rows
        if "sample_rows" in evidence_copy and len(evidence_copy["sample_rows"]) > 3:
            evidence_copy["sample_rows"] = evidence_copy["sample_rows"][:3]

        evidence_str = json.dumps(evidence_copy, indent=2, default=str)

        return (
            "You are an expert scientific research dataset cataloguer. "
            "Based strictly and solely on the provided evidence record below, draft high-quality metadata "
            "for an open research data repository.\n\n"
            "STRICT RULES (Adhere without exception):\n"
            "1. Output valid JSON only, conforming strictly to the requested schema.\n"
            "2. NEVER claim personal data, patient data, patient records, or patient identifiers unless an exact column name "
            "explicitly contains the word 'patient' (e.g. 'patient_id', 'patient_name'). "
            f"Given columns are: [{col_str}]. If there is no 'patient' column, do NOT mention 'patient' or 'patient identifiers'. "
            "For example, columns like 'visit_id', 'clinic_name', 'district', 'visit_date', 'age_group', 'diagnosis_category', 'treatment_days' "
            "represent clinic visit records or healthcare utilization, NOT patient identifiers.\n"
            "3. Add NO facts, assumptions, or institutions that are not directly present in the evidence.\n"
            "4. 'title': A clear, academic, descriptive dataset title (2 to 8 words).\n"
            "5. 'description': 2 to 4 concise sentences summarizing the dataset's variables, scope, and domain.\n"
            "6. 'keywords': A list of 3 to 7 relevant topical domain phrases (e.g. 'Public Health', 'Clinical Diagnoses', 'Healthcare Utilization'). "
            "CRITICAL: Keywords must be conceptual topic phrases. NEVER use 4-digit years (such as '2025' or '2024') or raw column names as keywords.\n"
            "7. 'language': Primary language of the dataset (e.g. 'English', 'Amharic', or 'en').\n"
            "8. 'instances_represent': Exactly one concise sentence describing what an individual row/record represents.\n"
            "9. 'data_collection': Describe collection method ONLY if the README or text evidence explicitly states how data was collected. "
            "If the evidence does not explicitly state the collection method, return 'unknown'.\n"
            "10. 'preprocessing': Describe data cleaning or preprocessing ONLY if the README or text evidence explicitly describes it. "
            "If not explicitly described in the evidence, return 'unknown'.\n"
            "11. 'category': Must be selected ONLY from the following list of allowed categories:\n"
            f"    {json.dumps(cats)}\n"
            "    If none of these clearly match, return 'unknown'. Never choose or suggest 'General Research'.\n"
            "12. 'academic_subject': Must be selected ONLY from the following list of allowed academic subjects:\n"
            f"    {json.dumps(subs)}\n"
            "    If none clearly match, return 'unknown'.\n"
            "13. 'evidence': A dictionary explaining where each suggestion came from (e.g. 'from column names', 'from README notes').\n\n"
            f"Evidence Record:\n{evidence_str}\n\n"
            f"Fallback title hint: '{fallback_title}'\n\n"
            "Respond with JSON strictly following the schema."
        )

    def _sanitize_output(self, data: Dict[str, Any], evidence: Dict[str, Any]) -> Dict[str, Any]:
        """Apply deterministic safeguards and negative constraints."""
        col_names = [str(c).lower() for c in evidence.get("column_names", [])]
        has_patient_col = any("patient" in c for c in col_names)

        def _clean_str(text: Optional[str]) -> Optional[str]:
            if not text or not isinstance(text, str):
                return text
            if not has_patient_col:
                # Remove inaccurate patient claims
                text = re.sub(r"\bpatient\s+identifiers?\b", "clinic visit records", text, flags=re.IGNORECASE)
                text = re.sub(r"\bpatient\s+clinical\s+visits?\b", "clinical visits", text, flags=re.IGNORECASE)
                text = re.sub(r"\bpatient\s+visits?\b", "clinic visits", text, flags=re.IGNORECASE)
                text = re.sub(r"\bpatient\s+intake\b", "visit intake", text, flags=re.IGNORECASE)
                text = re.sub(r"\bpatients?\b", "visits", text, flags=re.IGNORECASE)
            return text

        if data.get("title"):
            data["title"] = _clean_str(data["title"])
        if data.get("description"):
            data["description"] = _clean_str(data["description"])
        if data.get("instances_represent"):
            data["instances_represent"] = _clean_str(data["instances_represent"])
            # Ensure single sentence
            sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", data["instances_represent"]) if s.strip()]
            if sents:
                data["instances_represent"] = sents[0]
        if data.get("data_collection"):
            data["data_collection"] = _clean_str(data["data_collection"])
        if data.get("preprocessing"):
            data["preprocessing"] = _clean_str(data["preprocessing"])
        if data.get("category"):
            data["category"] = _clean_str(data["category"])
        if data.get("academic_subject"):
            data["academic_subject"] = _clean_str(data["academic_subject"])

        # Clean keywords: no years, no raw column names, no "patient" if not in cols
        raw_keywords = data.get("keywords") or []
        col_set = set(col_names)
        clean_kw: List[str] = []
        for kw in raw_keywords:
            kw_clean = _clean_str(str(kw).strip())
            if not kw_clean:
                continue
            # Filter out 4-digit years
            if re.match(r"^\d{4}$", kw_clean):
                continue
            # Filter out raw column names
            if kw_clean.lower().replace(" ", "_") in col_set or kw_clean.lower() in col_set:
                continue
            if kw_clean not in clean_kw:
                clean_kw.append(kw_clean)
        data["keywords"] = clean_kw[:7]

        # Unknown values handling
        for field in ("data_collection", "preprocessing", "category", "academic_subject"):
            val = str(data.get(field) or "").strip().lower()
            if not val or val in ("unknown", "none", "n/a", "general research", "null"):
                data[field] = None

        if isinstance(data.get("evidence"), dict):
            for k, ev_text in list(data["evidence"].items()):
                data["evidence"][k] = _clean_str(str(ev_text))

        return data

    def _validate_response(self, data: Any, evidence: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Validate that the parsed JSON contains required fields and correct types."""
        if not isinstance(data, dict):
            return None

        title = data.get("title")
        description = data.get("description")
        keywords = data.get("keywords")

        if not isinstance(title, str) or not title.strip():
            return None

        if not isinstance(description, str) or not description.strip():
            return None

        if not isinstance(keywords, list):
            if isinstance(keywords, str) and keywords.strip():
                keywords = [k.strip() for k in keywords.split(",") if k.strip()]
                data["keywords"] = keywords
            else:
                data["keywords"] = []

        if "language" not in data or not isinstance(data.get("language"), str):
            data["language"] = "English"

        if "evidence" not in data or not isinstance(data.get("evidence"), dict):
            data["evidence"] = {
                "title": "extracted from file characteristics",
                "description": "summarized from data structure",
                "keywords": "derived from domain topics",
            }

        # Apply negative constraints and bug fixes
        data = self._sanitize_output(data, evidence)
        return data

    def generate_metadata_suggestions(
        self,
        evidence: Dict[str, Any],
        fallback_title: str = "",
        available_categories: Optional[List[str]] = None,
        available_subjects: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Generate metadata suggestions using Ollama with up to 2 retries (3 attempts total)."""
        fallback_result = {
            "title": fallback_title.strip() or (evidence.get("file") or "Untitled Dataset"),
            "description": "",
            "keywords": [],
            "language": "English",
            "instances_represent": None,
            "data_collection": None,
            "preprocessing": None,
            "category": None,
            "academic_subject": None,
            "evidence": {},
            "status": "fallback",
        }

        endpoint = f"{self.base_url}/api/generate"
        prompt = self._build_prompt(
            evidence,
            fallback_title=fallback_title,
            available_categories=available_categories,
            available_subjects=available_subjects,
        )

        payload = {
            "model": self.model,
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "options": {
                "temperature": self.temperature,
            },
        }

        max_retries = 2
        total_attempts = 1 + max_retries

        for attempt in range(1, total_attempts + 1):
            try:
                logger.info(
                    "Sending prompt to Ollama model %s (attempt %d/%d)...",
                    self.model,
                    attempt,
                    total_attempts,
                )
                response = requests.post(
                    endpoint,
                    json=payload,
                    timeout=self.timeout_seconds,
                )

                if response.status_code != 200:
                    logger.warning(
                        "Ollama HTTP %d on attempt %d: %s",
                        response.status_code,
                        attempt,
                        response.text[:200],
                    )
                    continue

                raw_json = response.json()
                raw_text = raw_json.get("response", "").strip()

                if not raw_text:
                    logger.warning("Ollama returned empty response on attempt %d", attempt)
                    continue

                try:
                    parsed = json.loads(raw_text)
                except json.JSONDecodeError:
                    json_match = re.search(r"\{.*\}", raw_text, re.DOTALL)
                    if json_match:
                        parsed = json.loads(json_match.group(0))
                    else:
                        logger.warning("Could not parse JSON on attempt %d", attempt)
                        continue

                validated = self._validate_response(parsed, evidence)
                if validated:
                    validated["status"] = "success"
                    logger.info("Successfully generated metadata suggestions on attempt %d", attempt)
                    return validated

                logger.warning("Generated JSON failed schema validation on attempt %d", attempt)

            except Exception as exc:
                logger.warning("Error invoking Ollama on attempt %d: %s", attempt, exc)

        logger.error(
            "All %d attempts failed to generate valid metadata suggestions from Ollama. Falling back to empty defaults.",
            total_attempts,
        )
        return self._sanitize_output(fallback_result, evidence)
