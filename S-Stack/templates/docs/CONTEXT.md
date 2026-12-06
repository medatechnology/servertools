# CONTEXT — <repo name>

## What it is / terminology
<One paragraph + terms table if needed.>

## Stack
| Layer | Tech |
|---|---|
| Language | |
| HTTP | |
| DB | |
| Frontend | |
| Shared libs | |

## Architecture — layers, folders, data flow
<Tree + short flow. Route/handler → service → data; one owner per data source.>

## Conventions
- <naming / error envelope / config precedence / test commands>
- <anything unique that S-STACK does not already say>

## Environment / config
- Config source + precedence: <env > file > DB > default>.
- Required keys at startup: <...>.
- `.env.example` is the documented list; never commit real secrets.
