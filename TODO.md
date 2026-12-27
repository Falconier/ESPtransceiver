# To do

## Frequency drift (software only, no hardware changes)

Needs boards on USB: wait until they are plugged in before starting.

- [ ] **Auto-net.** When the receiver's AFC locks on the other station, set the transmit offset so the reply goes out on the
  frequency it was heard on. The crystal offset between boards (up to ~13 kHz) then cancels, since one board's error applies
  equally to its receive and transmit. Lives in `trx_board.py`; the records' ±19 kHz offset range covers the worst case.
- [x] **Per-board warm-up pre-compensation** and **die temperature compensation**: done together in `thermal_tx.py` with
  esp32-sdr-trx's thermal model (the firmware already reports the chip's temperature, `TX_OP_TEMP`); models per board in
  `thermal-models/`, see the README. A 2-minute carrier now moves 0.35-0.65 kHz instead of 2.5-4.6 kHz.
- [ ] **Thermal model, next:** cold starts. Let both boards rest an hour (or unplug them for half an hour), then
  `python scripts/cold_start.py A` (about 7 minutes); board B on another rest with `python scripts/cold_start.py B`. Then refit
  with every recording (the command is in `scripts/cold_start.py`).
