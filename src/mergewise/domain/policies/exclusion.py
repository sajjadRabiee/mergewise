from ..change_request import ChangeRequest


def is_excluded(cr: ChangeRequest) -> bool:
    """Drafts are not reviewed. Your own change requests are: you ask for a review of your own work by adding
    yourself as a reviewer."""
    return cr.draft
