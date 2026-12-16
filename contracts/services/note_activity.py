"""Record note-related actions in the same transaction as the write."""
from django.db import transaction
from django.utils import timezone

from contracts.models import NoteActivity, Reminder
from contracts.services.company_scope import scoped


EVENTS = {
    'note': 'Note added', 'edited': 'Note edited', 'assigned': 'Note reassigned',
    'created': 'Reminder created', 'changed': 'Reminder edited',
    'extended': 'Reminder extended', 'rescheduled': 'Due date changed',
    'completed': 'Reminder completed', 'reopened': 'Reminder reopened',
    'reassigned': 'Reminder reassigned', 'removed': 'Reminder deleted',
}


def record(note, actor, kind, detail='', reminder_id=None):
    NoteActivity.objects.create(note=note, actor=actor, kind=kind, detail=detail[:640],
                                reminder_id=reminder_id)


def _who(user):
    return user.username if user else 'Unassigned'


def _date(value):
    # Django accepts ISO strings on create and keeps them on the in-memory instance.
    day = Reminder._meta.get_field('reminder_date').to_python(value)
    return day.strftime('%b %d, %Y') if day else 'No date'


def reminder_event(reminder, actor, kind, detail=''):
    if reminder.note_id and reminder.company_id == reminder.note.company_id:
        title = reminder.reminder_title or 'Untitled reminder'
        record(reminder.note, actor, kind, f'{title} · {detail}' if detail else title, reminder.pk)


def created(reminder, actor):
    reminder_event(reminder, actor, 'created',
                   f'{_who(reminder.reminder_user)} · {_date(reminder.reminder_date)}')


@transaction.atomic
def save_reminder(reminder, actor):
    """Record each changed field group, including simultaneous edits from the note form."""
    old = None
    if reminder.pk:
        old = scoped(Reminder, reminder.company).select_for_update().get(pk=reminder.pk)
    if bool(old and old.reminder_completed) != bool(reminder.reminder_completed):
        reminder.reminder_completed_date = timezone.localdate() if reminder.reminder_completed else None
        reminder.reminder_completed_user = actor if reminder.reminder_completed else None
    reminder.save()
    if not reminder.note_id:
        return
    if not old:
        created(reminder, actor)
    else:
        if old.reminder_date != reminder.reminder_date:
            reminder_event(reminder, actor, 'rescheduled',
                           f'{_date(old.reminder_date)} → {_date(reminder.reminder_date)}')
        if old.reminder_user_id != reminder.reminder_user_id:
            reminder_event(reminder, actor, 'reassigned',
                           f'{_who(old.reminder_user)} → {_who(reminder.reminder_user)}')
        if old.reminder_title != reminder.reminder_title or old.reminder_text != reminder.reminder_text:
            reminder_event(reminder, actor, 'changed')
    if bool(old and old.reminder_completed) != bool(reminder.reminder_completed):
        reminder_event(reminder, actor, 'completed' if reminder.reminder_completed else 'reopened')


@transaction.atomic
def delete_reminder(reminder, actor):
    reminder_event(reminder, actor, 'removed')
    reminder.delete()
