from django.db import models


class DatasetLicense(models.TextChoices):
    CC0_1_0 = "CC0-1.0", "CC0 1.0 Universal"
    CC_BY_4_0 = "CC-BY-4.0", "CC BY 4.0 International"
    CC_BY_SA_4_0 = "CC-BY-SA-4.0", "CC BY-SA 4.0 International"
    AASTU_RESTRICTED = "AASTU-RESTRICTED", "AASTU Restricted License"
    CC_BY_NC_4_0 = "CC-BY-NC-4.0", "CC BY-NC 4.0 International"


DEFAULT_LICENSE_KEY = "CC-BY-4.0"

LICENSE_CATALOG = {
    "CC0-1.0": {
        "key": "CC0-1.0",
        "short_name": "CC0 1.0",
        "name": "CC0 1.0 Universal",
        "full_name": "Creative Commons Zero v1.0 Universal (CC0 1.0)",
        "description": "Free to share, adapt, and build upon for any purpose with no copyright restrictions worldwide.",
        "url": "https://creativecommons.org/publicdomain/zero/1.0/",
        "is_restricted": False,
        "badge_color": "green",
    },
    "CC-BY-4.0": {
        "key": "CC-BY-4.0",
        "short_name": "CC BY 4.0",
        "name": "Creative Commons Attribution 4.0",
        "full_name": "Creative Commons Attribution 4.0 International (CC BY 4.0)",
        "description": "Allows redistribution and adaptation in any format or medium, provided credit is appropriately given to the creators.",
        "url": "https://creativecommons.org/licenses/by/4.0/",
        "is_restricted": False,
        "badge_color": "blue",
    },
    "CC-BY-SA-4.0": {
        "key": "CC-BY-SA-4.0",
        "short_name": "CC BY-SA 4.0",
        "name": "Creative Commons Attribution-ShareAlike 4.0",
        "full_name": "Creative Commons Attribution-ShareAlike 4.0 International (CC BY-SA 4.0)",
        "description": "Allows remixing and adaptation even commercially, provided attribution is given and derivative works are licensed under identical terms.",
        "url": "https://creativecommons.org/licenses/by-sa/4.0/",
        "is_restricted": False,
        "badge_color": "indigo",
    },
    "AASTU-RESTRICTED": {
        "key": "AASTU-RESTRICTED",
        "short_name": "AASTU Restricted",
        "name": "AASTU Restricted Research License",
        "full_name": "AASTU-Approved Restricted Research Data License",
        "description": "Data access is subject to institutional approval, non-commercial academic research only, strict confidentiality, and institutional data-governance rules.",
        "url": "https://www.aastu.edu.et",
        "is_restricted": True,
        "badge_color": "amber",
    },
    "CC-BY-NC-4.0": {
        "key": "CC-BY-NC-4.0",
        "short_name": "CC BY-NC 4.0",
        "name": "Creative Commons Attribution-NonCommercial 4.0",
        "full_name": "Creative Commons Attribution-NonCommercial 4.0 International (CC BY-NC 4.0)",
        "description": "Allows non-commercial reuse and remixing with proper attribution. Commercial exploitation is prohibited without prior consent.",
        "url": "https://creativecommons.org/licenses/by-nc/4.0/",
        "is_restricted": False,
        "badge_color": "purple",
    },
}


def get_all_licenses_map(include_inactive=False):
    """Return built-in licenses merged with admin-created CustomLicense records."""
    catalog = {k: {**v, "is_custom": False, "is_active": True} for k, v in LICENSE_CATALOG.items()}
    try:
        from apps.datasets.models import CustomLicense
        qs = CustomLicense.objects.all() if include_inactive else CustomLicense.objects.filter(is_active=True)
        for custom in qs:
            if custom.key not in catalog:
                catalog[custom.key] = custom.to_catalog_dict()
    except Exception:
        pass
    return catalog


def is_valid_license(license_key):
    return bool(license_key and license_key in get_all_licenses_map())


def get_supported_licenses():
    return list(get_all_licenses_map().values())


def get_license_info(license_key):
    catalog = get_all_licenses_map(include_inactive=True)
    return catalog.get(license_key) or catalog.get(DEFAULT_LICENSE_KEY)


def get_system_default_license():
    try:
        from apps.admin_panel.models import SystemSetting
        setting = SystemSetting.objects.filter(key="default_dataset_license").first()
        if setting and setting.value in get_all_licenses_map():
            return setting.value
    except Exception:
        pass
    return DEFAULT_LICENSE_KEY


def get_credit_requirement_text(license_info, custom_terms=""):
    """Return human-readable attribution / credit requirement for a license."""
    key = (license_info or {}).get("key", DEFAULT_LICENSE_KEY)
    name = (license_info or {}).get("name") or key
    is_restricted = bool((license_info or {}).get("is_restricted"))
    upper_key = str(key).upper()

    if upper_key == "CC0-1.0":
        base = "No attribution is legally required (CC0 1.0 Public Domain Dedication), though academic citation is encouraged."
    elif is_restricted:
        base = (
            f"Restricted access under {name}: Institutional approval is required before downloading, "
            "and proper attribution must be given in any authorized research output."
        )
    elif "BY-NC-SA" in upper_key:
        base = f"Attribution and ShareAlike required under {name}; commercial use is prohibited."
    elif "BY-NC" in upper_key:
        base = f"Attribution required under {name}; commercial use is prohibited."
    elif "BY-SA" in upper_key:
        base = f"Attribution required under {name}; derivative works must be shared under the same license."
    elif "BY" in upper_key:
        base = f"Attribution required under {name}: Please cite this dataset and credit the creator(s)."
    else:
        base = f"Use of this dataset is governed by {name}. Please cite this dataset and credit the creator(s)."

    if (custom_terms or "").strip():
        return f"{base} Additional custom terms apply."
    return base


def get_dataset_license_context(dataset, release=None):
    """Return normalized license info for a dataset or specific release snapshot."""
    snapshot = getattr(release, "license_snapshot", None) if release is not None else None
    license_key = (
        (snapshot.get("identifier") if isinstance(snapshot, dict) and snapshot.get("identifier") else None)
        or getattr(dataset, "license", None)
        or DEFAULT_LICENSE_KEY
    )
    info = dict(get_license_info(license_key) or {})
    custom_terms = (
        snapshot.get("custom_terms", "")
        if isinstance(snapshot, dict) and "custom_terms" in snapshot
        else (getattr(dataset, "license_custom_terms", "") or "")
    )
    if isinstance(snapshot, dict) and snapshot:
        if snapshot.get("name"):
            info["name"] = snapshot["name"]
            info.setdefault("short_name", snapshot["name"])
            info.setdefault("full_name", snapshot["name"])
        if snapshot.get("url"):
            info["url"] = snapshot["url"]
    info["key"] = info.get("key") or license_key
    info["custom_terms"] = custom_terms
    info["is_restricted"] = bool(info.get("is_restricted"))
    info["credit_requirement"] = get_credit_requirement_text(info, custom_terms=custom_terms)
    return info


def is_dataset_license_restricted(dataset, release=None):
    return bool(get_dataset_license_context(dataset, release=release).get("is_restricted"))


def has_user_accepted_license(user, dataset, release=None):
    if not user or not user.is_authenticated:
        return False
    from apps.datasets.models import LicenseAcceptance

    ctx = get_dataset_license_context(dataset, release=release)
    return LicenseAcceptance.objects.filter(
        user=user,
        dataset=dataset,
        license_key=ctx["key"],
    ).exists()


def record_license_acceptance(user, dataset, *, release=None, context="download", ip_address=""):
    from apps.datasets.models import LicenseAcceptance

    ctx = get_dataset_license_context(dataset, release=release)
    return LicenseAcceptance.objects.create(
        user=user,
        dataset=dataset,
        release=release,
        license_key=ctx["key"],
        license_name=ctx.get("name") or ctx["key"],
        custom_terms_snapshot=ctx.get("custom_terms") or "",
        context=context,
        ip_address=ip_address or "",
    )

