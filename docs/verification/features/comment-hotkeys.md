# Comment shortcuts

Use the feature map's isolated instance with a commentable file and an editable session.
The sealed browser cases in `tests/browser_ui/files/test_comment_locations.py` also exercise
the report iframe and Markdown editor against the built app without sending a message.

1. Open an HTML report and select a phrase in the frame. Check the Add comment hint. Press
   Alt+Shift+C (Option+Shift+C on macOS). Type directly into the empty, focused comment box.
   Save the draft and check that the highlighted phrase and text match. Repeat with a 390 px
   viewport. The selection toolbar should fit on screen.
2. Repeat on a clean Markdown paragraph, PDF text, source code and the modified side of a diff.
   Check that no character was inserted into the source and the selected text is preserved.
3. With default preferences, use Alt+Shift+V to enter annotation mode, then Escape to leave.
   In Settings → Keyboard shortcuts, change Add comment and Toggle annotation mode. Verify
   the new hints and keys on the open file, then disable and reset each action. While recording
   a key, no comment or annotation should open.

Record the revision, viewport, platform and results. Use disposable fixtures and remove the
isolated instance per the feature map. Browser automation doesn't verify OS input methods.
