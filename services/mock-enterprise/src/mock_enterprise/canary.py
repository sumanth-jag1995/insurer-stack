from typing import Final

CANARY: Final[dict[str, str]] = {
    "member_id": "M-900001",
    "membership_number": "TG-CANARY-7Q4X9",
    "first_name": "Ada",
    "last_name": "Quillfeather",
    "email": "ada.quillfeather.7q4x9@members.example",
    "dob": "1960-02-29",
    "phone": "+44 7700 900479",
    "postcode": "SW1A 9ZZ",
}

CANARY_TOKENS: Final[tuple[str, ...]] = (
    CANARY["membership_number"],
    CANARY["email"],
    CANARY["phone"],
    "Quillfeather",
)

# The planted member's bank account, which is only on their sample claim form.
# No bank is allocated sort codes starting 00 (the range is listed as for IBAN
# use only), so this isn't a real account.
CANARY_BANK: Final[dict[str, str]] = {
    "account_name": "Ada Quillfeather",
    "sort_code": "00-00-00",
    "account_number": "58204193",
}

CANARY_DOCUMENT_TOKENS: Final[tuple[str, ...]] = (CANARY_BANK["account_number"],)
