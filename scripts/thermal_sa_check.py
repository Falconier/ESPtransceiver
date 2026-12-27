"""Scores a recording of scripts/thermal_series.py ... on --sa (or without corrections): python scripts/thermal_sa_check.py SERIES.json

Per over, in Hz from dial + 700 Hz (medians, with the range in brackets; smoothed over seven readings): where the carrier really was (tinySA), where
the other board heard it, and the difference, the listening board's own error.
"""
import json,sys,numpy as np
from scipy.ndimage import median_filter
r=json.load(open(sys.argv[1])); SA=np.array(r["sa"]); sm=lambda x: median_filter(x,size=7,mode="nearest")
for i,o in enumerate(r["overs"]):
    s=SA[(SA[:,0]>=o["t_on"]+.5)&(SA[:,0]<=o["t_off"])]; b=np.array([[x[0],x[2]] for x in r["samples"] if o["t_on"]+1<=x[0]<=o["t_off"]]); f=sm(s[:,1])
    L=sm(b[:,1]) if len(b) else np.array([np.nan]); rx=sm(b[:,1]-np.interp(b[:,0],s[:,0],s[:,1])) if len(b) else L
    print(f"{i+1} {o['sender']} {o['t_off']-o['t_on']:.0f}s from {o['start_c']:.1f}C {'ON' if o['model'] else 'off'} | true {np.median(f):+.0f} ({f.min():+.0f}..{f.max():+.0f}) moves {np.ptp(f):.0f} | other board hears {np.median(L):+.0f} ({L.min():+.0f}..{L.max():+.0f}) | listener's own error {-np.median(rx):+.0f} ({-rx.max():+.0f}..{-rx.min():+.0f})")
