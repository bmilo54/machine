from django.core.management.base import BaseCommand, CommandError

from apps.virtuals.telegram_billing import TelegramError, bot_token, chat_id, notify, recent_chats
from view_dashboards.helpers import account_billing_report


class Command(BaseCommand):
    help = (
        "Send billing news to the Telegram group: when billing becomes overdue or clears, "
        "and one summary a day. Run from cron every 15 minutes."
    )

    def add_arguments(self, parser):
        parser.add_argument("--find-chat", action="store_true", help="List chats the bot has seen, with their IDs.")
        parser.add_argument("--now", action="store_true", help="Send the summary now.")

    def handle(self, *args, **options):
        if not bot_token():
            raise CommandError("TELEGRAM_BOT_TOKEN is missing from local.py.")
        try:
            if options["find_chat"]:
                chats = recent_chats()
                if not chats:
                    self.stdout.write("No chats yet. Add the bot to the group, send /start@YourBotName there, and try again.")
                for key, kind, name in chats:
                    self.stdout.write("{}  {}  {}".format(key, kind, name))
                return
            if not chat_id():
                raise CommandError("TELEGRAM_CHAT_ID is missing from local.py. Use --find-chat to find it.")
            sent = notify(account_billing_report(), force=options["now"])
        except TelegramError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write("Sent {}.".format(sent) if sent else "Nothing new to send.")
