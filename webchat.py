# SPDX-License-Identifier: MIT
"""The chat page built into inferssd's server, in a window of its own.

It was Studio's Chat page before Studio had one, and keeps those conversations in its own storage. Importing
this fails without WebKitGTK, which nothing else in Studio needs.
"""

import json

import gi

gi.require_version("WebKit", "6.0")
from gi.repository import Adw, Gtk, WebKit  # noqa: E402

from engine import DATA_DIR  # noqa: E402


class WebChat(Adw.Window):
    def __init__(self, window):
        super().__init__(title="Engine's own chat page", default_width=1000, default_height=760,
                         application=window.get_application())
        settings = window.engine.settings
        self.address = f"http://127.0.0.1:{settings.port}"
        session = WebKit.NetworkSession.new(str(DATA_DIR / "web-data"), str(DATA_DIR / "web-cache"))
        scripts = WebKit.UserContentManager()
        # The page keeps its settings in localStorage; give it the server's API key before it starts.
        script = ("try{var k='LlamaCppWebui.config';var c=JSON.parse(localStorage.getItem(k)||'{}');"
                  f"c.apiKey={json.dumps(settings.api_key)};"
                  "localStorage.setItem(k,JSON.stringify(c));}catch(e){}")
        scripts.add_script(WebKit.UserScript.new(script, WebKit.UserContentInjectedFrames.TOP_FRAME,
                                                 WebKit.UserScriptInjectionTime.START, [f"{self.address}/*"], None))
        web = WebKit.WebView(network_session=session, user_content_manager=scripts)
        web.connect("decide-policy", self.on_decide_policy)
        web.load_uri(self.address + "/")
        view = Adw.ToolbarView(content=web)
        view.add_top_bar(Adw.HeaderBar())
        self.set_content(view)

    def on_decide_policy(self, _view, decision, kind):
        # Links out of the page open in the default browser.
        if kind not in (WebKit.PolicyDecisionType.NAVIGATION_ACTION, WebKit.PolicyDecisionType.NEW_WINDOW_ACTION):
            return False
        action = decision.get_navigation_action()
        uri = action.get_request().get_uri()
        local = uri.startswith((self.address + "/", "about:", "blob:", "data:"))
        clicked = action.get_navigation_type() == WebKit.NavigationType.LINK_CLICKED
        if not local and uri.startswith("http") and (clicked or kind == WebKit.PolicyDecisionType.NEW_WINDOW_ACTION):
            Gtk.UriLauncher.new(uri).launch(self, None, None, None)
            decision.ignore()
            return True
        return False
