# Docpointer

**Demo:** https://docpointer.jayantbansal.com

Docpointer finds fields in an invoice or a receipt, and shows where each value is on the page.

The AI model does not write the value. It returns the numbers of the words that answer a field, and our code copies the text of those words. A second AI read of the page image checks the copy. If the two reads differ in more than the format, the field gets the status `check`. Letter case, most spaces, and the separators of the same number are format.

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

The `final` set has 30 documents with 301 fields. 10 documents are clean, 10 have light blur and noise, and 10 have strong blur and noise. We made the set after the second read was in the design. The table shows the fourth run, with `gpt-6-luna` (`eval/runs/20261223T152230-final-gpt-6-luna.json`). The status `check` marked 18 of 21 wrong values in the first run, 17 of 19 in the second and the third run, and 17 of 18 in the fourth run. Between the runs, we changed the comparison rules, the prompts and the word layout, because other test documents showed errors.

A value is correct when it is the same as the printed text. Letter case and the type of a dash do not count. The spaces in an amount do not count. A wrong separator and a wrong or lost currency mark are errors.

| Each read alone | Correct |
| --- | --- |
| OCR and word selection | 283 of 301 (94%) |
| Second read of the image | 295 of 301 (98%) |

| Complete pipeline | Fields |
| --- | --- |
| Correct, status `ok` or `not_found` | 276 |
| Correct, but status `check` (false alarm) | 7 |
| Wrong, and status `check` | 17 |
| Wrong, and status `ok` | 1 |

The wrong value with the status `ok` is `04/01/2028-03/31/2029` for `04/01/2028 - 03/31/2029`: only two spaces are different. In the first three runs, `460,35` for `460,35 €` also had the status `ok`. We then added a rule: a currency mark that only the second read finds gives the status `check`. The run files before the fourth run do not count a lost currency mark as an error, but the numbers above do. One document costs about $0.0006, calculated from the token count and the OpenAI prices of December 2026. It has a median time of 2.8 s on a laptop. The small demo server is slower: 5 to 14 s in three runs.

**Limits of this result**

- The documents are synthetic, and one author made all of them. Real scans can give a different result.
- No wrong digit or letter had the status `ok` in this set. This does not mean that such an error cannot occur. Both reads can make the same error.
- In the development set, one amount has a wrong decimal separator and the status `ok`: `579.77 EUR` for `579,77 EUR`. The number is the same, so our rule accepts it.
- An earlier test set of 24 documents showed five wrong values with the status `ok`. That result was the reason for the second read, so we do not count that set as a test of the complete pipeline.
- The check of subtotal, tax and total accepts a difference if a printed amount explains it. It can miss a wrong total.
- We also tried 31 more difficult documents with 280 fields: letters, tables, receipts and forms. In the first try, six wrong values in one document had the status `ok`, because a comma or a semicolon of the sentence was in the value. We corrected this error. In the next try, 8 values were wrong and 3 were missed, and all had the status `check`. We used these documents to improve the code, so this is not an independent test. They are not in the repository.
- Both OpenAI requests use a strict JSON schema with one key for each field, so the shape of the answer is always the same. Two runs on the 12 development documents gave the same value, second value and status for all 84 fields. With a lower reasoning effort, 81 of 84 statuses were the same, and the cost was about 9% lower. We keep `medium`.
- The set is not new to us after the first run, so the later runs are a weaker proof than the first.
- Most errors come from OCR: a wrong separator, a lost minus sign, a joined word.

Run it again with `.venv/bin/python eval/run_eval.py --set final --max-usd 0.07`. It uses your OpenAI key.

## Backend

- The API stores each job in Postgres and returns an id. The page asks for the result.
- A worker takes jobs with `FOR UPDATE SKIP LOCKED` and a time lease. If a worker stops, a different worker takes the job.
- Each job runs in two new processes. One opens the file and runs the OCR. The other one sends the OpenAI requests. On Linux, both have a memory limit. The worker stops them after 60 seconds.
- A hostile file can end only its own job. If a file crashes its process or needs more than 10 seconds to open, the user gets the error `broken_file`. The API process does not open a PDF.
- A temporary OpenAI error gets a second try. A permanent error fails immediately with a clear code.
- An `Idempotency-Key` header prevents a second job for the same request.
- The logs are JSON and contain times, tokens and cost. They contain no document text.

`eval/load_test.py --kill-worker` tests the queue with a fake pipeline and no cost. It sends 300 jobs from 40 clients and stops one worker. All jobs finished in our run. The repository does not contain the output.

## Security

- The process that opens a file has no OpenAI key and no database address. Its answer is JSON and PNG data, not a pickle.
- On Linux, the other processes block access to their memory and environment. The API process of the one-container image does not get the OpenAI key.
- The browser gets no key. The page shows data only as text. Its content policy allows only its own script and style, and requests only to its own server.
- The model has no tools and no secret in its prompt. Text in a document can still try to change a value. The second read and the status `check` reduce this risk, but do not remove it.
- A result has a random id and no login. A person with the id can read the result until it expires.

## Limits

| Limit | Value |
| --- | --- |
| File | PDF, PNG or JPEG, 5 MB, 3 pages, 20 million pixels, 3000 words |
| Fields | 20 for each request |
| Live runs | 10 each hour for one IP address, 100 in 24 hours for all users. A run that ends with an error before the OpenAI requests has a separate limit of 30 each hour |
| At the same time | 5 uploads and 5 jobs for one IP address. 8 uploads and 20 jobs for all users. The API answers more requests with `429` and `Retry-After` |
| Upload time | 30 seconds |
| Storage | The file is deleted after the job. The result expires after 1 hour, and the running worker deletes it. If the server is off, it deletes the result at the next start |

The limits in this table are settings in `src/docpointer/config.py`. Set a hard spend limit on the OpenAI project too.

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
