"""Bounded account deletion retention-review triage."""
from celery import shared_task


@shared_task
def review_due_account_deletions():
    from accounts.deletion import review_due_account_deletions as review
    return review(limit=100)
