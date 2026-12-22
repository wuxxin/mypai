# Morning Review

Fragt den Schlaf der letzten Nacht und die Energie, bietet den Affirmations-Reset und schließt mit dem Stand. Skala, Pole und Wortlaut gehören `LIFEOS/USER/CUSTOMIZATIONS/SKILLS/Interview/MoodProtocol.md` (Zeiger: `USER/KNOWLEDGE/mood_tracking.md`); diese Datei besitzt nur die Form des Morgens.

## Ideal State

- Zwei Fragen plus ein Angebot, in **einem** interaktiven Formular: Schlafqualität (SC) mit seinen Polen („wie erholt bist du aufgewacht?"), Energie (E) mit den Protokollpolen, dazu eine Checkbox „Affirmation gemacht?" — mehr nicht, ein Morgen hat keine Zeit für Blöcke.
- Kein Rating wird erschlossen; keine Analyse im Lauf; keine der LifeOS-Eigenflächen (R, F, C, CF) wird gefragt — die gehören zu Pulse (`PREFERENCES.md` § Frageordnung).
- Antworten landen als `bun LIFEOS/TOOLS/State.ts log "SC+2 …" --source interview --review morning`; ein gemachtes „Ja" bei der Affirmation ist `reset A`, kein Rating. Notizen wörtlich aus seinen Worten.
- Der Schluss ist eine Zeile: was gesetzt wurde, was offen blieb. Kein Trend, keine Deutung, kein Graph.

## Anti-criteria

- Kein Gesamturteil am Morgen (H gehört ans Ende eines Interviews, nie an den Anfang eines Tages).
- Kein Nachfragen bei „übersprungen"; fehlende Dimensionen werden benannt, nicht gefüllt.
- Keine Frage nach Dauer, Stunden, Sensorwerten — Schlaf wird als Erholung gefragt; die Zahlenseite ist Messung, kein Rating.

## Tool contract

- Formular: eine Radio-Gruppe je Dimension mit genau den sechs Werten (−3 −2 −1 +1 +2 +3, nie 0, keine Vorauswahl), dazu die Checkbox für A und ein freies Notizfeld.
- Pro Antwort ein Aufruf: `bun LIFEOS/TOOLS/State.ts log "<CODE><±N> [Notiz]" --source interview --review morning` (Codes: `SC`, `E` entsprechend `State.ts` `MOOD_COLUMNS`); Reset: `bun LIFEOS/TOOLS/State.ts reset A`.
- Null-Antwort = diese eine Frage neu stellen, nie 0 schreiben, nie klemmen.

## Zeitplan

Bewusst **kein** Job verdrahtet: es existiert keiner für das Abendreview (im StateLog-Skill als P1 geführt) und keiner für den Morgen. Der Ort dafür wäre eine `[[job]]`-Zeile in `USER/CONFIG/PULSE.user.toml` (user-tier, mergt über `PULSE.toml`; Schema siehe dort: name/schedule/type="script"/command/timeout_ms/output/enabled). Bis dahin ist der Morgen ein Aufruf: „mach das Morgen-Review".
