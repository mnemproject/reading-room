"""Every word a person reads on "Set up my mnembyte home", in one place, for the five-language list. `{…}` is filled in by
`mnembyte_setup_api.py`; the template escapes. The words of the connect form are in `mnembyte_connect_words.py`. The prompts Claude
works from are in `data/wizards/mnembyte/`; their titles and "done when" are the ones here (a test holds them equal)."""
from __future__ import annotations

#: In order. `will`: what is about to happen. `stays`: what stays on this computer. `done`: what done looks like.
STEPS = {
    "connect": {
        "title": "Connect with a code",
        "will": "You get a code on the site and type it here. This computer makes a key of its own. You then let it in on the site, "
                "with your password and your two-step code.",
        "stays": "This computer's key never leaves it, and it never learns your password. Portkey looks after your home's key.",
        "done": "The site let this computer in, and this page says connected."},
    "look": {
        "title": "Look at your home",
        "will": "This Reading Room opens your home, so that you can see the places it may save to.",
        "stays": "What you open is read here, on this computer. Nothing in your home changes.",
        "done": "Your home is open here and you can see its places."},
    "profile": {
        "title": "Write your profile",
        "will": "You write your profile and choose your name on the site. This computer is never let into your profile, so nobody can "
                "change it from here.",
        "stays": "Nothing is sent from this computer. Claude can help you find the words, and you put them on the site.",
        "done": "Your profile says who you are, and you told this page so."},
    "channel": {
        "title": "Name your first channel",
        "will": "You pick a place for your channel, and give the channel a name and one kind of work. The kind cannot be changed later; "
                "the name can.",
        "stays": "It waits here until you save it. A locked copy goes to your home's storage, where nobody sees it before you save.",
        "done": "Your channel has a name."},
    "work": {
        "title": "Bring in one piece of work",
        "will": "You pick one file. It is locked with the key of the place you picked and put there. Showing it on a channel's page for "
                "others is a later step of its own.",
        "stays": "Your own file stays where it is, unchanged. The locked copy goes to your home's storage and shows nowhere before you "
                 "save.",
        "done": "One piece of your work is in the place you picked."},
    "license": {
        "title": "Say what others may do with it",
        "will": "You pick a license for the piece. It says what others may do with it, and it names you as the one who decides.",
        "stays": "It waits here with the piece until you save.",
        "done": "The piece has a license."},
    "save": {
        "title": "Save it to your home",
        "will": "You see everything that waits, and where it goes. When you press Save, this computer signs it with its own key and it "
                "becomes part of your home's history. That history is kept for good.",
        "stays": "This computer's key stays here. Nothing is saved before you press Save.",
        "done": "The piece is saved in your home, and nothing of it still waits here."},
    "making": {
        "title": "Start a making record",
        "will": "You name the next thing you make and the folder it is in. From then on this Reading Room writes down whose work goes into "
                "it, so that they are credited.",
        "stays": "The record stays on this computer until you save it. What you only looked at is never saved.",
        "done": "One project has a making record."},
}

WORDS = {
    "title": "Set up my mnembyte home",
    "lede": "Eight steps, from your code to your first saved piece. Do them yourself here, or let Claude do some of them with you. You can "
            "stop at any time and come back: this page looks at what is really done.",
    "start": "Start",
    "need": "You need an account on {site}, with two-step sign-in on. That is where you get your code.",
    "all_done": "Your home is set up.",
    "all_done_note": "Your first piece is saved. What you skipped is still here if you want it later.",
    "to_connect": "Set up my home, step by step",
    "will": "What happens",
    "stays": "What stays on this computer",
    "done_when": "Done when",
    "look_again": "Look again",

    "state_done": "done",
    "state_now": "your turn",
    "state_waiting": "later",
    "state_skipped": "skipped",
    "state_working": "Claude is on it",
    "state_accepted": "ready for Claude",
    "state_unavailable": "not available yet",
    "state_unread": "cannot be read now",
    "waits": "This comes after the steps above.",

    "skip": "Skip this step",
    "reopen": "Do it after all",
    "skip_license": "Without a license, others may only look at it or listen to it.",

    "claude": "Do this step with Claude",
    "claude_note": "This is what Claude will work from. It is a start, not a yes to anything: only you can type the code, let a machine in, "
                   "and press Save.",
    "claude_accept": "Use this with Claude",
    "claude_undo": "Do it myself after all",
    "claude_say": "Now say this to Claude: “{ask}”",
    "claude_ask": "Work on my next step in setting up my mnembyte home.",
    "claude_working": "Claude ({session}) is working on this step.",
    "claude_quiet": "It has been quiet for a long time.",
    "claude_back": "Take it back",
    "claude_wrote": "Claude ({session}) wrote:",

    "connected": "Connected to {home} as “{name}”.",
    "connection": "This connection",
    "waits_here": "Not saved yet: {n}. If you disconnect now, that is lost to this page, because a new connection gets a new key. Save it "
                  "first.",
    "left": "What you had not saved before you connected again did not come along. Bring it in again.",
    "left_maybe": "It could not be checked whether everything was saved before you connected again. Look through your home, and bring in "
                  "again what is missing.",
    "left_place": "What you brought into “{place}” is not saved yet. It still waits there, on this computer.",
    "left_home_maybe": "It could not be checked whether everything you brought into “{home}” was saved there. If it was not, it did not "
                       "come along to this home.",
    "left_home": "What you had not saved in “{home}” was not saved, and it did not come along to this home.",

    "no_open_yet": "Opening your home here is not available yet. An update of this Reading Room brings it, and you go on from here.",
    "open": "Yes, it is mine. Open it",
    "places": "This computer may save to:",
    "place_open": "Look inside",

    "profile_go": "Open your profile on the site",
    "name_go": "Choose your @name on the site",
    "profile_note": "Your home goes by the name you choose there. This page cannot see your profile, so say when it is done.",
    "profile_done": "I have written it",
    "person_did": "You said this is done.",

    "place": "Where does your channel go?",
    "place_note": "Pick your first channel. The library is for files that only you see.",
    "place_pick": "Use this one",
    "place_change": "Pick another place",
    "place_is": "Your channel goes into “{place}”.",
    "more_channels": "Adding more channels to your home is not available yet.",
    "channel_name": "Its name",
    "channel_medium": "The kind of work",
    "channel_make": "Name it",
    "channel_is": "“{title}”, for {medium}.",

    "file": "Your file",
    "file_note": "A picture, a GIF, a sound or a video. Other kinds of work cannot carry a license here yet.",
    "work_title": "Its title",
    "work_title_note": "Leave it empty to use the file's name.",
    "work_add": "Bring it in",
    "work_is": "“{title}”",

    "license_pick": "Others may",
    "license_name": "How they must name you",
    "license_name_note": "For the licenses that say they must name you. It is saved with the license, for everybody to read.",
    "license_add": "Use this license",
    "license_is": "{label}.",
    "license_names": "They must name you as “{name}”.",

    "target": "This is where it goes. Go on only if it is right.",
    "waiting": "This is everything that waits to be saved there:",
    "kind_added": "new", "kind_modified": "changed", "kind_removed": "taken out",
    "row_support": "Descriptions that go with it: {n}",
    "message": "A few words about this save",
    "message_note": "They are saved with it. Everybody who may read this place can see them.",
    "message_default": "My first piece: {title}",
    "save": "Save to my home",
    "unlinked": "These do not point to anything else in your home yet:",
    "unlinked_note": "That is normal for a first piece.",
    "save_anyway": "Save them as they are",
    "saved_but": "It is saved. But this Reading Room could not finish its own notes about it, so the same things may still seem to wait here. "
                 "Look at them before you save again.",
    "saved_look": "Look at it in your home",

    "making_go": "Start a making record",
    "making_later": "This Reading Room does not have making records yet. An update brings them; there is nothing to do now.",
    "making_unread": "The making records on this computer could not be read now. Nothing of them changed. Open “Making” to see why.",
}

#: What a channel can be for. The keys are `market.MEDIUMS`.
MEDIUMS = {"images": "pictures", "photography": "photographs", "music": "music", "video": "video", "shorts": "short videos",
           "podcasts": "podcasts", "books": "books", "vr": "VR", "ar": "AR"}

#: The licenses to pick from, most closed first. The keys are `licenses.PRESETS`.
LICENSES = {
    "all-rights-reserved": ("Only look or listen", "All rights reserved. Nobody may keep, change or sell it."),
    "personal-use": ("Keep it for themselves", "They may save it and take it with them. They may not change it or earn with it."),
    "cc-by-nc": ("Share and change it, but not earn with it", "CC BY-NC 4.0. They must name you."),
    "cc-by-nd": ("Share it and earn with it, but not change it", "CC BY-ND 4.0. They must name you."),
    "cc-by-sa": ("Do anything, if they share the same way", "CC BY-SA 4.0. They must name you."),
    "cc-by": ("Do anything, if they name you", "CC BY 4.0."),
    "cc0": ("Do anything at all", "CC0 1.0. You give up your rights to it, and that cannot be taken back."),
}

PROBLEMS = {
    "click": "Only you can do this, with a click on this page.",
    "run": "The notes of this setup could not be used. Nothing in your home changed. {why}",
    "moved": "That step is not open any more. This page now shows how it is.",
    "unreadable": "Your home could not be read now. You may be offline. Nothing changed, and what you did is kept. Try again in a little "
                  "while.",
    "not_connected": "This computer is not connected to your home, so nothing can be saved there. Connect it first.",
    "not_open": "Your home is not open here yet.",
    "no_channel": "This computer may not save to any place in your home. On {site}, open “Your machines” and remove this computer. Then "
                  "disconnect here, connect again with a new code, and pick your first channel when you let it in.",
    "place": "Pick one of the places this computer may save to.",
    "place_waits": "What you brought in here is not saved yet. Save it first, or take it out in your Reading Room, and then pick another "
                   "place.",
    "target": "What you agreed to is not where this would go now. Nothing was done. Look at the place again.",
    "channel_name": "Give the channel a name of 1 to 80 characters.",
    "medium": "Pick the kind of work.",
    "no_file": "Pick a file first.",
    "file_kind": "That file cannot be brought in here yet. " + WORDS["file_note"],
    "file_waits": "Another file named “{why}” waits to be saved there already. Nothing was replaced. Give your file another name.",
    "file_there": "A file named “{why}” is in your home already, from today. Give your file another name.",
    "work_title": "Give it a title of 1 to 200 characters.",
    "license": "Pick one of the licenses.",
    "license_name": "This license says they must name you. Write how, in 1 to 200 characters.",
    "license_other": "This license is in your home already, and there it names “{why}”. Write that name, or pick another license.",
    "refused": "That was not done. {why}",
    "site_says": "Nothing was saved. {why}",
    "nothing": "Nothing waits to be saved.",
    "changed": "What waits to be saved is not what you were shown. Nothing was saved. Look at it again.",
    "message": "Write a few words about this save.",
    "conflict": "Something else was saved there at the same moment. Nothing of yours was saved, and it still waits here. Press Save again.",
    "clash": "Something in your home was changed in another way since. Nothing of yours was saved, and it still waits here. Pressing Save "
             "again will not help: open the place in your Reading Room and look at what waits there.",
    "asleep": "{why}",
    "save_failed": "It was not saved, or this Reading Room could not tell. What still waits is shown below. {why}",
}
