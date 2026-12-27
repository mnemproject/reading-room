"""Every word a person reads on the "Connect to mnembyte" page, in one place, for the five-language list. `{…}` is filled in by
`mnembyte_connect_api.py`; the template escapes. Nothing the site sent is ever shown but a home's and a channel's name."""
from __future__ import annotations

WORDS = {
    "title": "Connect to mnembyte",
    "lede": "Connect this Reading Room to your home, so that it can save there. This computer makes a key of its own, which "
            "never leaves it. It never learns your password.",
    "site": "The site this talks to",
    "bad_site": "The mnembyte address this Reading Room is set to use is not a safe one, so nothing can be sent. It must start with "
                "https:// and have nothing after the name.",
    "how": "On {site}, sign in, open “Your machines” and press “Connect a Reading Room”. Type the code it shows here.",
    "code": "The code",
    "name": "A name for this computer",
    "name_note": "2 to 32 letters or digits; spaces, dots, dashes. It is what you will see on the site.",
    "next": "Next",
    "review_title": "Is this right?",
    "review_site": "This Reading Room will connect to",
    "review_name": "This computer will be called",
    "review_sends": "It sends the code, that name, and the public half of a key made on this computer for this. Nothing has been sent yet.",
    "send": "Connect to {site}",
    "back": "Go back",
    "check": "Check",
    "check_note": "The site shows this check too. If it is not the same, do not let the machine in there.",
    "home": "The code belongs to the home",
    "channels": "It may save to",
    "ask": "Look again",
    "is_mine": "Is “{home}” your home? If you do not know it, somebody gave you their code: do not open it.",
    "not_claimed": "Somebody chose this name. It is not a claimed @name, and anybody can choose any name, so it does not show whose home "
                   "this is.",
    "is_mine_not_claimed": "Did you make the code yourself, signed in on {site}? The name “{home}” does not show that this home is yours. If "
                           "somebody gave you the code, do not open it.",
    "open": "Yes, it is mine. Open it",
    "forget_title": "Disconnect here",
    "forget_note": "This Reading Room stops using its key for this home. To make sure that the key can no longer save, also remove this "
                   "computer on {site}, under “Your machines”. The keys stay in this computer's vault, so what they open could still be "
                   "opened here.",
    "forget": "Disconnect here",
    "again": "Connect again",
}

STATES = {
    "waiting": "Waiting for you. On the site, open “Your machines”, compare the check, pick the channels and let it in.",
    "connecting": "You let it in, and the site has not finished yet. It takes up to a few minutes.",
    "connected": "Connected.",
    "declined": "It was not let in, or not in time. Nothing can be saved with this key.",
    "removing": "This computer is being removed from the home, and the site has not finished. It takes about ten minutes. Do not save "
                "there with it any more.",
    "removed": "This computer was removed from the home. It can no longer save there, and the site no longer gives it files. Anything it "
               "already opened may still be here.",
    "unsure": "The site did not answer clearly, so this may or may not have reached it. If this computer is listed there under “Your "
              "machines”, remove it. Then connect again with a new code.",
    "forgotten": "Disconnected here.",
}

PROBLEMS = {
    "bad_site": WORDS["bad_site"],
    "bad_code": "That is not a code. It has 12 letters and digits, in three groups of four.",
    "bad_name": "That name cannot be used. " + WORDS["name_note"],
    "stale": "That page is out of date. Nothing was sent. Start again.",
    "live": "This Reading Room is connected already. Disconnect it first.",
    "none": "There is no connection to look at.",
    "no_key": "The key could not be made or opened on this computer. Nothing was sent.",
    "offline": "The site could not be reached. Nothing was sent.",
    "ask_failed": "The site did not answer clearly. Nothing changed. Try again in a little while.",
    "limit": "Too many tries. Wait ten minutes.",
    "form": "The site did not understand this Reading Room. One of the two may need an update.",
    "site": "The site says this was meant for another site. Nothing was connected.",
    "signature": "The site could not check this computer's key. Nothing was connected.",
    "clock": "This computer's clock is wrong by more than 5 minutes. Set it, then try again.",
    "code": "That code cannot be used. It may be wrong, used, or older than 15 minutes. Get a new one on the site.",
    "closed": "The site connects no Reading Rooms now, or you have no home there yet.",
    "unknown": "The site does not know this computer. It may have been removed.",
    "other_home": "The site now names another home than the one your code belonged to. This Reading Room will not open it.",
    "not_yet": "It is not connected yet, so there is nothing to open.",
    "not_built": "This computer is connected. Opening the home here is not built yet: until it is, nothing can be read or saved "
                 "through this connection.",
    "open_failed": "The home could not be opened now. Nothing changed. Try again in a little while.",
    "home_no_address": "The site is not set up yet to open homes in Reading Rooms: it does not say where the home is kept. Nothing "
                       "changed. This is for the people who run the site to fix.",
    "home_later": "The site could not read the home just now. Nothing changed. Try again in a little while.",
    "home_newer_key": "This home uses a newer kind of key, which this Reading Room cannot read yet. It may need an update.",
    "home_no_chain": "The chain the home is on could not be reached, so nothing could be checked. Nothing changed. Try again in a "
                     "little while.",
    "home_wrong": "What the site says about this home is not what the chain says, or not what it was before. This Reading Room will not "
                  "open it.",
    "home_no_seat": "The chain does not let this computer save in every channel the site names. It may have been removed, or the chain "
                    "may be a little behind. Nothing changed. Look again.",
    "not_closed": "The home could not be closed on this computer. Try again.",
}
