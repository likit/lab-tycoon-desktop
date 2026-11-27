"""Suggestions for an editable ttk combobox without moving typing focus."""
import tkinter as tk
from tkinter import ttk


def attach_suggestions(combo, search_text):
    """Show matching labels below combo while typing; preserve exact selection."""
    popup = tk.Toplevel(combo)
    popup.withdraw()
    popup.overrideredirect(True)
    popup.transient(combo.winfo_toplevel())
    frame = ttk.Frame(popup, borderwidth=1, relief='solid')
    frame.pack(fill='both', expand=True)
    listing = tk.Listbox(frame, exportselection=False, takefocus=False,
                         activestyle='none', borderwidth=0, font=combo.cget('font'))
    scrollbar = ttk.Scrollbar(frame, orient='vertical', command=listing.yview)
    listing.configure(yscrollcommand=scrollbar.set)
    listing.pack(side='left', fill='both', expand=True)
    scrollbar.pack(side='right', fill='y')
    previous = combo.get()

    def hide(event=None):
        popup.withdraw()

    def choose(event=None):
        nonlocal previous
        selection = listing.curselection()
        if not selection:
            return
        combo.set(listing.get(selection[0]))
        previous = combo.get()
        combo.configure(values=list(search_text))
        hide()
        combo.focus_set()
        combo.icursor(tk.END)
        combo.event_generate('<<ComboboxSelected>>')
        return 'break'

    def clicked(event):
        if listing.size():
            index = listing.nearest(event.y)
            if listing.bbox(index) and event.y < sum(listing.bbox(index)[1::2]):
                listing.selection_clear(0, tk.END)
                listing.selection_set(index)
                return choose()
        return 'break'

    def move(event):
        if not popup.winfo_viewable():
            return
        selection = listing.curselection()
        index = (selection[0] if selection else -1) + (1 if event.keysym == 'Down' else -1)
        index = max(0, min(listing.size() - 1, index))
        listing.selection_clear(0, tk.END)
        listing.selection_set(index)
        listing.see(index)
        return 'break'

    def typed(event):
        nonlocal previous
        text = combo.get()
        if text == previous:
            return
        previous = text
        terms = text.casefold().split()
        matches = [label for label, searchable in search_text.items()
                   if all(term in searchable for term in terms)]
        combo.configure(values=matches)
        listing.delete(0, tk.END)
        if not text or text in search_text or not matches:
            hide()
            return
        listing.insert(tk.END, *matches)
        listing.configure(height=min(8, len(matches)))
        popup.update_idletasks()
        height = listing.winfo_reqheight() + 2
        below = combo.winfo_rooty() + combo.winfo_height()
        y = below if below + height <= combo.winfo_screenheight() else combo.winfo_rooty() - height
        popup.geometry(f'{combo.winfo_width()}x{height}+{combo.winfo_rootx()}+{max(0, y)}')
        popup.deiconify()
        popup.lift()
        # No focus or grab: the entry continues receiving subsequent keystrokes.

    combo.bind('<KeyRelease>', typed, add='+')
    combo.bind('<Down>', move, add='+')
    combo.bind('<Up>', move, add='+')
    combo.bind('<Return>', lambda event: choose() if popup.winfo_viewable() else None, add='+')
    combo.bind('<Escape>', hide, add='+')
    combo.bind('<Tab>', hide, add='+')
    combo.bind('<FocusOut>', hide, add='+')
    combo.bind('<Button-1>', hide, add='+')
    combo.bind('<<ComboboxSelected>>', hide, add='+')
    listing.bind('<ButtonPress-1>', clicked)
    return popup
