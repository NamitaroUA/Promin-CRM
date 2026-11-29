from django.conf import settings
from django.test.runner import DiscoverRunner


class SafeTestRunner(DiscoverRunner):
    """Tests never reach external services configured in a local .env."""

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        settings.DISCORD_NEW_POST_WEBHOOK = ""
