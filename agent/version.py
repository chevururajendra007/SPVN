"""App version. Bump APP_VERSION (and the same constant in app/index.html) on every release.
Raise MIN_VERSION to force everyone on an older version to update before they can continue."""
APP_VERSION = "2026.12.17.3"
MIN_VERSION = "2026.12.17.1"  # forced: the new security rules block the old app's map library
NOTES = "Daily backups, activity log for the super admin, and admin deletions need super admin approval."
