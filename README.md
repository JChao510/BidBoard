# SAM.gov Daily Opportunity Bot

Every morning BidBoard pulls everything posted on SAM.gov the day before, drops stuff you can't bid on (award notices, justifications, surplus sales), cuts anything with a listed value under $5k, and gives you an HTML digest + CSV. It can also email you or post to Discord.

## 1. Get a SAM.gov API key (free)
1. Make an account at sam.gov and sign in.
2. Go to Account Details and generate a Public API Key.

## 2. Run it on GitHub Actions (free, no laptop needed)
1. Make a new **private** GitHub repo and push this folder to it.
2. Repo > Settings > Secrets and variables > Actions > New repository secret:
   - `SAM_API_KEY` (required)
   - Email (optional): `SMTP_USER` (your Gmail), `SMTP_PASS` (a Gmail **app password**, not your normal password), `EMAIL_TO`
   - Discord (optional): `DISCORD_WEBHOOK`
3. Actions tab > "SAM.gov daily digest" > Run workflow, to test it right now.

It runs daily at 6:17 AM Arizona time. Digests get committed to `digests/` (`latest.html` is always the newest).

## 3. Or run it locally
```bash
export SAM_API_KEY=your_key
python3 sam_bot.py                    # yesterday
python3 sam_bot.py --date 12/15/2026  # a specific day
```
Open `digests/latest.html`.

## Filters (config.json)
| key | what it does |
|---|---|
| `min_value` | drop notices whose listed dollar value is below this |
| `keep_types` | notice types to keep |
| `naics_prefixes` | e.g. `["333", "541330"]` (machinery, engineering services) |
| `keywords` / `exclude_keywords` | title matching |
| `states` | place of performance, e.g. `["AZ"]` |
| `set_asides` | e.g. `["SBA"]` for small business set-asides |

## Heads up: the dollar filter
Most solicitations on SAM.gov **don't list a dollar value at all**; the price is what you bid. The value floor only bites when a value is in the data, so notices with no value are kept and marked "Not listed". In practice the floor barely matters anyway: federal rules only require posting on SAM.gov for buys above roughly $20k-25k, so nearly everything there is already well above $5k.
