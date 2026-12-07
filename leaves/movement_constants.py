"""
Constants and dynamic database loaders for the Staff Movement (Field Visit / Movement Log) module.

Includes defaults and DB-backed helpers for:
- AMC clients
- Service and repair support options
- Setup and installation options
- Department choices
"""

from django.db.utils import OperationalError, ProgrammingError


# ---------------------------------------------------------------------------
# Default AMC Clients (used for initial migration seeding & fallback)
# ---------------------------------------------------------------------------

AMC_CLIENTS = [
    "Central Agricultural Laboratory",
    "Chandragiri Municipality",
    "Civil Service Hospital",
    "Commission of Investigation on Enforced Disappeared Persons (CIEDP)",
    "Dakshinkali Municipality",
    "Department of Information and Broadcasting (DOIB)",
    "Department of National ID and Civil Registration (DONIDCR)",
    "Department of Tourism (DOT)",
    "Department of Transport Management (DOTM)",
    "e-Governance Board",
    "Federal Secretariat Construction and Management Office (FSCMO)",
    "Felm Nepal",
    "Finn Church Aid Nepal",
    "Infrastructure Development Office Lalitpur",
    "IRRI Nepal",
    "Mantri Quarter",
    "Ministry of Agriculture, Forests and Environment (MoAFE)",
    "Ministry of Health and Food Safety (MoHFS)",
    "Ministry of Infrastructure Development (MOID)",
    "Ministry of Law, Justice and Parliamentary Affairs (MoLJPA)",
    "Ministry of Youth, Labour and Employment",
    "National Academy of Vocational Training",
    "National Animal Science Research Institute",
    "National Commercial Crops Research Center",
    "National Horticulture Research Center",
    "National Judicial Academy",
    "National Medicine Laboratory",
    "National Potato Research Program",
    "Nepal Development Society",
    "Office of the President of Nepal",
    "Office of the Prime Minister and Council of Ministers (OPMCM)",
    "Panchashil Multipurpose Co-operative Ltd.",
    "Patan Academy of Health Sciences",
    "Project Directorate (ADB)",
    "Shree Investment & Finance Company Ltd.",
    "TIA Customs Office",
    "TIA Customs Office Airport",
    "प्रधानमन्त्री निवास",
    "राष्ट्रपति निवास",
    "सभामुख निवास",
]


# ---------------------------------------------------------------------------
# Default Service & Repair Support
# ---------------------------------------------------------------------------

SERVICE_REPAIR_SUPPORT = [
    "Desktop Repair",
    "Laptop Repair",
    "Printer Repair",
    "Photocopy Machine Repair",
    "AC Repair",
    "CCTV Repair",
    "Network Problem",
    "Telephone Problem",
    "Electricity Repair",
]


# ---------------------------------------------------------------------------
# Default Setup & Installation Support
# ---------------------------------------------------------------------------

SERVICE_SETUP_INSTALL = [
    "Desktop Setup",
    "Laptop Setup",
    "Network Setup",
    "AP Setup",
    "Telephone Setup",
    "Electrical Points Setup",
    "CCTV Installation and Configuration",
]


# Combined default service checkbox options
SERVICE_CHECKBOXES = SERVICE_REPAIR_SUPPORT + SERVICE_SETUP_INSTALL


# ---------------------------------------------------------------------------
# Default Department Choices
# ---------------------------------------------------------------------------

DEPARTMENT_CHOICES = [
    "Administration (प्रशासन)",
    "Accounts (लेखा)",
    "Store (जिन्सी)",
    "Sachiwalaya (सचिवालय)",
    "Meeting Hall (सभा हल)",
    "Law (कानुन)",
    "Beruju (बेरुजु)",
    "IT (सूचना प्रविधि)",
    "Secretary Office (सचिव)",
    "Joint-Secretary (सहसचिव)",
    "Under-Secretary (उपसचिव)",
    "Section Office (शाखा अधिकृत)",
    "Senior Assistant (नायब सुब्बा)",
]


def get_movement_options_context():
    """
    Fetch active movement options from the database grouped by category.
    Falls back to static defaults only if the table has not been migrated yet.
    """
    try:
        from leaves.models import MovementOption

        rows = list(
            MovementOption.objects.filter(is_active=True)
            .order_by("sort_order", "name", "id")
            .values_list("category", "name")
        )
        grouped = {
            MovementOption.CATEGORY_AMC_CLIENT: [],
            MovementOption.CATEGORY_SERVICE_REPAIR: [],
            MovementOption.CATEGORY_SERVICE_SETUP: [],
            MovementOption.CATEGORY_DEPARTMENT: [],
        }
        for category, name in rows:
            if category in grouped:
                grouped[category].append(name)

        service_repair = grouped[MovementOption.CATEGORY_SERVICE_REPAIR]
        service_setup = grouped[MovementOption.CATEGORY_SERVICE_SETUP]
        return {
            "amc_clients": grouped[MovementOption.CATEGORY_AMC_CLIENT],
            "service_repair_support": service_repair,
            "service_setup_install": service_setup,
            "service_checkboxes": service_repair + service_setup,
            "department_choices": grouped[MovementOption.CATEGORY_DEPARTMENT],
        }
    except (OperationalError, ProgrammingError):
        return {
            "amc_clients": list(AMC_CLIENTS),
            "service_repair_support": list(SERVICE_REPAIR_SUPPORT),
            "service_setup_install": list(SERVICE_SETUP_INSTALL),
            "service_checkboxes": list(SERVICE_CHECKBOXES),
            "department_choices": list(DEPARTMENT_CHOICES),
        }


def get_amc_clients():
    """Return list of active AMC client names from the database."""
    return get_movement_options_context()["amc_clients"]
