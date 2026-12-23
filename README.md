# Docpointer

**Demo:** https://docpointer.jayantbansal.com

Docpointer finds fields in an invoice or a receipt, and shows where each value is on the page.

The AI model does not write the value. It returns the numbers of the words that answer a field, and our code copies the text of those words. A second AI read of the page image checks the copy. If the two reads differ, the field gets the status `check`.

This is a demo of one idea. All documents in this repository are synthetic.

## How it works

| Step | Who does it |
| --- | --- |
| 1. Check the file: type, size, pages, pixels | Our code |
| 2. Read the words, with a box and a score for each word | RapidOCR on our server |
| 3. Select the words that answer each field | OpenAI. It returns word numbers only |
| 4. Read each value from the page image, as a check | OpenAI, at the same time as step 3 |
| 5. Copy the words, compare the two reads, check formats and totals | Our code |

Each field has a value, a box, a score, a status (`ok`, `check` or `not_found`) and the reasons for the status.

**Why two reads?** The OCR score does not show each error. In the sample "Noisy scan", OCR reads `$3,568.00` as `53,568.00` with a score of 0.96. The second read finds the difference.

**Why not use only the second read?** It is correct more often (see below). But it gives no position on the page and no sign that a value can be wrong.

## Results

The `final` set has 30 documents with 301 fields. 10 documents are clean, 10 have light blur and noise, and 10 have strong blur and noise. We made the set after the second read was in the design. The table shows the third run, with `gpt-6-luna`. The status `check` marked 18 of 20 wrong values in the first run, and 17 of 18 in the second and the third run. Between the runs, we changed the comparison rules, the prompts and the word layout, because other test documents showed errors.

A value is correct when it is the same as the printed text. Letter case does not count. A wrong separator is an error.

| Each read alone | Correct |
| --- | --- |
| OCR and word selection | 283 of 301 (94%) |
| Second read of the image | 295 of 301 (98%) |

| Complete pipeline | Fields |
| --- | --- |
| Correct, status `ok` or `not_found` | 277 |
| Correct, but status `check` (false alarm) | 6 |
| Wrong, and status `check` | 17 |
| Wrong, and status `ok` | 1 |

The wrong value with the status `ok` differs from the page only in spaces: `04/01/2028-03/31/2029` for `04/01/2028 - 03/31/2029`. One document costs about $0.0006, calculated from the token count and the OpenAI prices of December 2026. It has a median time of 2.6 s on a laptop.

**Limits of this result**

- The documents are synthetic, and one author made all of them. Real scans can give a different result.
- Apart from the error in spaces, no wrong value had the status `ok`. This does not mean that such an error cannot occur. Both reads can make the same error.
- An earlier test set of 24 documents showed five wrong values with the status `ok`. That result was the reason for the second read, so we do not count that set as a test of the complete pipeline.
- The check of subtotal, tax and total accepts a difference if a printed amount explains it. It can miss a wrong total.
- We also tried 31 more difficult documents with 280 fields: letters, tables, receipts and forms. With the version before the third run, six wrong values in one document had the status `ok`. Each had a comma or a semicolon of the sentence after the value. We corrected this error, and that document is now correct in two of two runs. We did not run the other documents again as a full set.
- Both OpenAI requests use a strict JSON schema with one key for each field, so the shape of the answer is always the same. Two runs on the 12 development documents gave the same value, second value and status for all 84 fields. With a lower reasoning effort, 81 of 84 statuses were the same, and the cost was about 9% lower. We keep `medium`.
- The set is not new to us after the first run, so the later runs are a weaker proof than the first.
- Most errors come from OCR: a wrong separator, a lost minus sign, a joined word.

Run it again with `.venv/bin/python eval/run_eval.py --set final --max-usd 0.07`. It uses your OpenAI key.

## Backend

- The API stores each job in Postgres and returns an id. The page asks for the result.
- A worker takes jobs with `FOR UPDATE SKIP LOCKED` and a time lease. If a worker stops, a different worker takes the job.
- Each job runs in a new process. On Linux, this process has a memory limit. The worker stops it after 60 seconds. A hostile file can end only its own job. The API process does not open a PDF.
- A temporary OpenAI error gets a second try. A permanent error fails immediately with a clear code.
- An `Idempotency-Key` header prevents a second job for the same request.
- The logs are JSON and contain times, tokens and cost. They contain no document text.

`eval/load_test.py --kill-worker` tests the queue with a fake pipeline and no cost. It sends 300 jobs from 40 clients and stops one worker. All jobs finished in our run.

## Limits

| Limit | Value |
| --- | --- |
| File | PDF, PNG or JPEG, 5 MB, 3 pages, 20 million pixels, 3000 words |
| Fields | 20 for each request |
| Live runs | 10 each hour for one IP address, 100 in 24 hours for all users. A run that fails before the OpenAI requests does not count |
| At the same time | 5 uploads and 5 jobs for one IP address. 8 uploads and 20 jobs for all users. The API answers more requests with `429` and `Retry-After` |
| Upload time | 30 seconds |
| Storage | The file is deleted after the job. The result expires after 1 hour, and the running worker deletes it. If the server is off, it deletes the result at the next start |

All limits are settings in `src/docpointer/config.py`. Set a hard spend limit on the OpenAI project too.

## Privacy

The server sends the words and the page image to OpenAI, with `store=false`. Do not upload a private document.

## Run it

You need Docker. A live run also needs an OpenAI key.

```bash
cp .env.example .env
```

Put the key in `.env`. Then start the services and open http://localhost:8000.

```bash
docker compose up --build
```

The page and the saved samples also work without a key. Only the live runs need it.

The image runs everything in one container. `DEPLOY.md` has the steps and the memory use.

| Variable | Use |
| --- | --- |
| `OPENAI_API_KEY` | Key for the live runs |
| `DATABASE_URL` | Address of the Postgres database |
| `OCR_THREADS` | Set it to the number of CPUs of the container |
| `TRUSTED_PROXY_HOPS` | Number of addresses that the proxies add to `X-Forwarded-For`, 2 on Railway. If it is wrong, the limit for each IP address is wrong |
| `ALLOWED_ORIGIN` | Address of a static copy of the page on a different host |

`.venv/bin/python scripts/build_pages.py https://api.example.com` makes that static copy in `dist/`. It shows the saved samples also when the API is off.

## Develop

```bash
python3.13 -m venv .venv && .venv/bin/pip install -c requirements.lock -e ".[dev]"
```

```bash
docker compose up -d postgres && .venv/bin/pytest
```

`CONTRACT.md` describes the API and the error codes.
