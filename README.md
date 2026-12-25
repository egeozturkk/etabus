# etabus

[Türkçe](README.tr.md)

etabus predicts when a bus will reach your stop in İstanbul.

The city has a public web service with the position of every bus, but it leaves out which line each bus is running. So etabus has to
work that out first, from the path a bus is following and the lines it ran on recent days. Then it estimates when the bus
will reach each stop ahead.

This is a personal project, and there is no app to install. The data collector and the prediction service have been running
on one small cloud server since October 2026. Most code comments and documents are in Turkish.

## Try it

You need Python 3.10 or newer and nothing else:

```bash
python3 -m demo
```

In a few seconds this makes up a small city (4 lines that share an avenue, 24 buses, 4 mornings of noisy GPS), predicts
arrivals, and shows them next to what really happened:

```
   Stop 59 at 08:30
   line  bus    predicted       actually came
   D3    X303   08:38 ( 8 min)  08:39
   D4    X403   08:39 ( 8 min)  08:39
   D1    X103   08:45 (14 min)  08:44
```

The data is invented, and traffic on the last morning is slower on purpose. The demo shows how the system works. For how
accurate it is, see the İstanbul results below. LightGBM and the GTFS-RT output are not part of the demo.

## How it works

1. Record the position of about 6,900 vehicles every minute (`collector/`).
2. Compare each bus's GPS trace with the route shapes, and with its recent history, to find its line (`matching/`).
3. Work out when each bus passed each stop (`passing/`), and learn how long each stop-to-stop hop usually takes at that time
   of day (`eta/`).
4. Adjust for today: how slow is the city right now, and how long did the last few buses take on the road ahead?
   (`eta/`, `live/`)
5. Let a LightGBM model correct part of the error that is left (`eta/`).
6. Publish the result as JSON and as GTFS-Realtime, which a routing engine such as MOTIS can read (`realtime/`, `live/`).

Every night it checks the previous day's predictions against what the buses did, then rebuilds its tables. The trained
LightGBM trees are turned into plain Python, so the live service needs only the standard library.

## How good is it?

These are average errors in minutes, measured on real buses in İstanbul.

15 October 2026, about 9.3 million predictions, using travel times learned from the two days before:

| Time to arrival | Line's average speed only (like a static timetable) | With travel times and live correction |
|---|---|---|
| 0-5 min | 1.1 | **0.6** |
| 5-10 min | 2.4 | **1.2** |
| 10-20 min | 4.1 | **1.9** |
| 20-40 min | 7.1 | **3.7** |
| 40-60 min | 11.3 | **6.6** |

What LightGBM adds, on live predictions from 8-21 December 2026 (the model was trained only on earlier days):

| Time to arrival | Without LightGBM | With LightGBM |
|---|---|---|
| 0-5 min | **0.53** | 0.54 |
| 5-10 min | **1.00** | 1.03 |
| 10-20 min | 1.64 | **1.59** |
| 20-40 min | 3.00 | **2.77** |
| 40-60 min | 5.41 | **4.70** |

It cuts the error by 7% overall, but slightly hurts waits under 10 minutes. The two tables use different days, so don't
compare one with the other.

Some things to know before trusting these numbers:

- The first table takes each bus's line from the operator's records, so it does not include mistakes in finding the line. On
  that same day etabus found a line for buses in service 57% of the time, and 98.3% of those were right.
- Nobody stood at the stops with a watch. "Actual" arrival times are worked out from GPS points too.
- With LightGBM, more buses come earlier than shown. The live service shortens its predictions to make up for that; the
  table above is without that step.
- I have not compared it with other apps.
- It covers buses only. Metrobüs lines all use the same road and can't be told apart, so they get no prediction.

All the measurements are in [docs/eta-durum.md](docs/eta-durum.md), in Turkish.

## Run it on İstanbul data

No real data is included, so you have to collect it first:

```bash
python3 -m unittest discover -s tests -t .   # the tests use a local fake server, never the real one
python3 -m collector probe                   # can you reach the service? (2 calls to the rate-limited one)
python3 -m collector run                     # keep collecting into data/
```

Then run these in order. Each command has `--help`.

| Step | Command |
|---|---|
| Repair the published GTFS | `python3 -m gtfsprep` |
| Get stop passing times for one day | `python3 -m passing run --date YYYY-MM-DD` |
| Train on some days, test on another | `python3 -m eta evaluate --train … --test …` |
| Replay a recorded day through the live engine | `python3 -m live replay --date YYYY-MM-DD` |
| Run the live service | `python3 -m live serve` |
| Run all the nightly steps | `python3 scripts/vm/nightly.py --data data` |

Training LightGBM needs the packages in `requirements-ml.txt`. Serving predictions does not.

Please don't raise the request limit. The position service allows 100 requests an hour and can block you for hours if you go
over; the collector stops at 90. If you want to add a contact address to the client name, set `ISTMAP_CONTACT`. (`istmap` is
the project's old name, and you will still see it in service names and settings.)

## Using it for another city

The travel-time table, live correction and LightGBM steps should mostly carry over. `collector/`, `matching/` and
`gtfsprep/` are written for İstanbul, and the time zone, trip ID format and day types are still hard-coded.

The remaining folders: `scripts/` and `deploy/` have the nightly job, analysis scripts and systemd examples. `docs/` and
`ref/` have data notes, measurements, made-up sample responses and the holiday calendar. `demo/` is the made-up city.

## Licence

The code is [MIT](LICENSE). Public transit data is under the İBB Open Data Licence, see [DATA_LICENSES.md](DATA_LICENSES.md).
The project is not affiliated with or endorsed by İBB, İETT or any other operator.
