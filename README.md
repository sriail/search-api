<div align="center">

# Search API

A JSON API for Bing web search, running on Cloudflare Workers.<br>
Send a query and get up to 100 results with titles, links, descriptions and favicons.

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/sriail/search-api)

[Usage](#usage) · [Deployment](#deployment) · [IP notice](#ip-notice) · [How it works](#how-it-works) · [License](./LICENSE.md)

</div>

It is written in Python with no third-party packages, and needs no API key, database or build step.

> [!IMPORTANT]
> **Callers' IP addresses are sent to Microsoft (Bing).** Each search passes the caller's IP address. See the [IP notice](#ip-notice) before you share your API with anyone.

## Usage

Both forms work the same way:

```http
GET /api/search?q=jazz+history&results=25
GET /api/search/q=jazz+history&results=25
```

| Parameter | Required | Default | Description |
|---|---|---|---|
| `q` | Yes | | Search query, up to 500 characters. URL-encode it. |
| `results` | No | `10` | Number of results, from 1 to 100. Higher values are treated as 100. |

Example request (using public endpoint):

```http
GET /api/search?q=jazz+history&results=1 HTTP/1.1
Host: bing-search-api.mackinleymorrone.workers.dev

```

Example response:

```json
{
  "time_ms": 471,
  "status": { "code": 200, "message": "OK" },
  "query": "jazz history",
  "results_requested": 1,
  "results_count": 1,
  "results": [
    {
      "favicon": "https://th.bing.com/th/id/ODF.INhCOd4qElPoejfhZYl17A?w=32&h=32&qlt=90&pcl=fffffa&o=6&pid=1.2",
      "url": "https://en.wikipedia.org/wiki/Jazz",
      "pathway": "https://en.wikipedia.org › wiki › Jazz",
      "title": "Jazz - Wikipedia",
      "description": "Jazz is a music genre that originated in the African-American communities of New Orleans, Louisiana, in the late 19th and early 20th …"
    }
  ]
}
```

If some pages could not be fetched, you still get the results that were found, plus a `warnings` list saying what went wrong.

<details>
<summary>Error codes</summary>

Errors use the same JSON format, with the reason in `status.message`.

| Code | Meaning |
|---|---|
| `400` | `q` is missing or too long, or `results` is not a positive whole number |
| `403` | The caller is not in `ALLOWED_ORIGINS` |
| `404` | Unknown path |
| `405` | Method other than `GET` or `OPTIONS` |
| `429` | Bing is rate limiting the service |
| `500` | Internal error (details are in the Worker's logs) |
| `502` | Bing could not be reached, refused the request or returned an unreadable page |
| `504` | Bing timed out |

</details>

## Deployment

### Option 1: Deploy button

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/sriail/search-api)

Cloudflare copies this repository to your GitHub or GitLab account, then builds and deploys it to your Cloudflare account.

### Option 2: Wrangler

You need a [Cloudflare account](https://dash.cloudflare.com/sign-up), [Node.js](https://nodejs.org/) and [Git](https://git-scm.com/).

1. Get the code:

   ```sh
   git clone https://github.com/YOUR_USERNAME/YOUR_REPO.git
   cd YOUR_REPO
   ```

2. Sign in to Cloudflare:

   ```sh
   npx wrangler login
   ```

3. Deploy:

   ```sh
   npx wrangler deploy
   ```

   > If your account already has a Worker called `bing-search-api`, this replaces it. To avoid that, change `name` in `wrangler.toml` first.

4. Wrangler prints your API's address. Try it:

   ```sh
   curl "https://bing-search-api.YOUR_SUBDOMAIN.workers.dev/api/search?q=hello&results=5"
   ```

To run it on your own computer, use `npx wrangler dev`. Larger searches may come back short there, because Wrangler does not pass on the caller's IP address locally.

### Option 3: Free endpoint

> [!NOTE]
> Due to bots, we limit the free endpoint to only 7 results per request. you can deploy your own using the steps above for 100 results per request (and above if confgured)

For testing, feel free to use our free endpoint at [https://search-api.sriail.workers.dev/](https://search-api.sriail.workers.dev/) using get

### Settings

`ALLOWED_ORIGINS` in `wrangler.toml` controls who can use the API. Deploy again after changing it.

| Value | Who can use it |
|---|---|
| `"*"` (default) | Anyone |
| `"https://mysite.com"` | Pages on that site |
| `"203.0.113.7,198.51.100.0/24"` | Those IP addresses |

Separate several entries with commas; websites and IP addresses can be mixed.

> [!WARNING]
> The default lets anyone who finds the address use your API. Website entries are not real security either, because programs other than browsers can fake the `Origin` header. Use IP entries for stricter control.

### Cloudflare limits

The Workers Free plan allows 10 ms of CPU time per request. In local tests, a 10-result search used about 20 ms and a 100-result search about 170 ms, so larger searches may need the Workers Paid plan. See [Workers limits](https://developers.cloudflare.com/workers/platform/limits/).

## IP notice

**What is sent:** the IP address of whoever calls the API goes to Bing (Microsoft) with every search, in the `CF-Connecting-IP` header. The search query goes too. The caller's cookies, user agent and other headers do not.

**Why:** without it, Bing answers every page request with page 1, which limits a search to about 10 results.

**What this means for you:**

- If a website calls the API from the browser, Microsoft receives each visitor's IP address. Tell your users, for example in your privacy policy.
- If your own server calls the API, Microsoft receives your server's IP address instead.
- Results can vary with the caller's IP address and location.

The Worker's code does not store searches or IP addresses. Cloudflare handles the traffic under its own policies.

## How it works

1. **Check:** the Worker checks that the caller is allowed and the parameters are valid.
2. **Fetch page 1:** it requests the first Bing page and keeps the session cookies in memory for that search only.
3. **Fetch the rest:** it uses those cookies to request the other pages, up to six at a time.
4. **Parse:** it reads each page with Cloudflare's `HTMLRewriter`, using regular expressions for anything that is missing. Parsing starts while later pages are still downloading.
5. **Clean up:** it replaces Bing's redirect links with the real addresses and removes duplicates.
6. **Fill gaps:** if there are still too few results, it fetches more pages, up to 15 in total, then returns the JSON.

| File | Purpose |
|---|---|
| `index.py` | The whole Worker. The Bing selectors are at the top, for when Bing changes its layout. |
| `wrangler.toml` | Worker name and settings |

## Disclaimer

This is an unofficial project, not affiliated with or endorsed by Microsoft or Cloudflare. It reads Bing's public web pages, so it can stop working when Bing changes them. You are responsible for following Bing's terms of use and the privacy laws that apply to you. For more information, read the [Microsoft Service Agreement (MSA)](https://www.microsoft.com/servicesagreement) and the [Cloudflare Terms of Service](https://www.cloudflare.com/website-terms/).
