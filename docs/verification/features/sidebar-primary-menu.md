# Sidebar menus

Use an isolated browser profile and the built SPA with the browser UI contract fixtures.
Run the two viewport cases in `tests/browser_ui/test_page_header_clearance.py::test_sidebar_primary_menu`
and the mobile Usage clearance check in the same file. Keep the screenshots from the test output.

1. At 390 × 844 open the sidebar on Usage. New session and Inbox remain visible. More menus
   starts collapsed and names Usage beside the count. At 1280 × 800 it starts expanded.
2. Toggle More menus. The session list gains height on collapse and the grouped destinations
   remain reachable on expansion. Check the primary menu has no horizontal overflow.
3. Open the adjustment control, uncheck Usage and select Done. Collapse again. Usage stays
   visible and System status folds away. The settings action stays reachable even if no items
   are grouped.

Run the web tests for PrimaryNavMenu, Sidebar and ExtensionPrimaryNavigation to cover persistence,
unavailable storage, separate screen sizes, extensions, keyboard focus and feature switches.
Screenshots use fixture data and do not prove a server deployment. Close the isolated profile
after the run. Keep the test output separately from the working tree.
