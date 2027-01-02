# designzgenius.com: three email settings to fix

Your email now runs on Google Workspace, but three settings in your domain's DNS still describe the old setup.
Until they are fixed, some of the mail you send can land in spam or be refused, most often by companies on
Microsoft 365 (Outlook). Your DNS is managed in **Cloudflare** (dash.cloudflare.com → designzgenius.com → **DNS**
→ **Records**). Each fix takes about two minutes.

Checked on 21 December 2026.

## 1. Tell the world Google may send your mail (SPF)

The current record lists five old web-hosting servers (GoDaddy and HostGator) and not Google:

```
v=spf1 ip4:68.178.170.133 +a +mx +ip4:148.66.158.136 +ip4:97.74.81.97 +ip4:192.185.81.214 +ip4:50.87.153.5 ~all
```

In Cloudflare, **edit** that TXT record on `designzgenius.com` (do not add a second one; two SPF records count as
none). Replace its content with:

```
v=spf1 include:_spf.google.com ~all
```

**One question first:** does your website, or anything else hosted at GoDaddy or HostGator, still send email as
@designzgenius.com (contact forms, order confirmations)? If yes, or if you are not sure, keep those servers in for
now:

```
v=spf1 include:_spf.google.com ip4:68.178.170.133 ip4:148.66.158.136 ip4:97.74.81.97 ip4:192.185.81.214 ip4:50.87.153.5 ~all
```

## 2. Sign your mail (DKIM)

This one starts in the Google admin console, because Google makes the key.

1. Sign in at **admin.google.com** as the admin (info@designzgenius.com).
2. **Apps → Google Workspace → Gmail → Authenticate email.**
3. Choose designzgenius.com, click **Generate new record**, keep **2048** bits and prefix `google`, click
   **Generate**.
4. Google shows a TXT record name (`google._domainkey`) and a long value starting `v=DKIM1; k=rsa; p=`.
5. In Cloudflare, **Add record**: Type **TXT**, Name `google._domainkey`, Content: paste the whole value exactly
   as Google shows it, in one piece. Save.
6. Wait about an hour, go back to the same Google page and click **Start authentication**. The status should
   change to "Authenticating email".

Do not generate the key a second time after publishing it: each new key replaces the last, and the one in
Cloudflare would then no longer match.

## 3. Say what to do with fakes (DMARC)

In Cloudflare, **Add record**: Type **TXT**, Name `_dmarc`, Content:

```
v=DMARC1; p=none; rua=mailto:info@designzgenius.com
```

`p=none` changes nothing about delivery yet; it tells receivers you have a policy and sends you weekly reports of
who sends mail as your domain. After a few weeks of clean reports it can be tightened to `p=quarantine`.

## When it is done

Tell us and we will check all three from outside. Changes are usually visible within an hour.
