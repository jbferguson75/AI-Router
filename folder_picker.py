"""Browse host folders from the Streamlit interface."""

import os
from pathlib import Path
from string import ascii_uppercase

import streamlit as st


PICKER_KEY = "open_folder_picker"


def folder_field(label, key, help_text):
    field, browse = st.columns([5, 1], vertical_alignment="bottom")
    value = field.text_input(label, key=key, help=help_text)
    if browse.button("Browse…", key=f"browse_{key}", help=f"Browse for {label.lower()}"):
        folder = Path.home()
        if value.strip():
            try:
                entered = Path(value.strip()).expanduser().resolve()
                folder = next((path for path in (entered, *entered.parents) if path.is_dir()), folder)
            except (OSError, RuntimeError, ValueError):
                pass
        st.session_state[PICKER_KEY] = {"label": label, "field": key, "folder": folder}
    return value


def places():
    home = Path.home()
    if os.name != "nt":
        return list(dict.fromkeys((home, Path(home.anchor))))
    from ctypes import windll

    mask = windll.kernel32.GetLogicalDrives()
    drives = [Path(f"{letter}:\\") for index, letter in enumerate(ascii_uppercase) if mask & (1 << index)]
    return [home, *drives]


def navigate(destination):
    picker = st.session_state.get(PICKER_KEY)
    if picker is None:
        return
    try:
        if isinstance(destination, str) and not destination.strip():
            raise ValueError("Choose an existing folder.")
        folder = Path(destination).expanduser().resolve(strict=True)
        if not folder.is_dir():
            raise ValueError("Choose an existing folder.")
    except (OSError, RuntimeError, ValueError):
        picker["error"] = "That folder is unavailable. Choose an existing folder on the AI Router computer."
    else:
        picker["folder"] = folder
        picker.pop("error", None)


def select_folder(key, folder):
    st.session_state[key] = str(folder)
    close_picker()


def close_picker():
    st.session_state.pop(PICKER_KEY, None)


@st.dialog("Choose a folder", on_dismiss=close_picker)
def render_folder_picker():
    picker = st.session_state.get(PICKER_KEY)
    if picker is None:
        # The button callback can close the picker before the dialog-only rerun starts.
        st.rerun()
    folder = picker["folder"]
    field = picker["field"]
    view_key = f"{field}_{folder}"
    st.caption(f"{picker['label']} on the AI Router computer")
    st.text(str(folder))
    location, go = st.columns([5, 1], vertical_alignment="bottom")
    location_key = f"location_{view_key}"
    location.text_input("Go to folder path", key=location_key)
    go.button("Go", key=f"go_{field}", on_click=lambda: navigate(st.session_state[location_key]))

    places_key = f"places_{view_key}"
    shortcuts, up = st.columns([5, 1], vertical_alignment="bottom")
    shortcuts.selectbox(
        "Locations", places(), index=None, key=places_key,
        on_change=lambda: navigate(st.session_state[places_key]) if st.session_state[places_key] else None,
    )
    up.button("Up", key=f"up_{field}", disabled=(folder == folder.parent), on_click=navigate, args=(folder.parent,))
    if picker.get("error"):
        st.error(picker["error"])

    try:
        subfolders = sorted((child for child in folder.iterdir() if child.is_dir()), key=lambda child: child.name.casefold())
    except OSError:
        st.error("Unable to list this folder.")
        subfolders = []
    if subfolders:
        child_key = f"subfolder_{view_key}"
        st.selectbox(
            "Open a subfolder", subfolders, index=None, key=child_key, format_func=lambda child: child.name,
            on_change=lambda: navigate(st.session_state[child_key]) if st.session_state[child_key] else None,
        )

    select, cancel = st.columns(2)
    select.button("Use this folder", key=f"use_{field}", type="primary", on_click=select_folder, args=(field, folder))
    cancel.button("Cancel", key=f"cancel_{field}", on_click=close_picker)
