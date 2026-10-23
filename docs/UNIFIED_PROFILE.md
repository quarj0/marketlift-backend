# Unified account and seller profile

The marketplace profile editor is `/account/profile`. Account, mobile and Selling
navigation all lead there; `/selling/profile` redirects to it. Buyers see private
account details and an entry point for selling. Sellers additionally see public
profile editing, a public preview link and verification status with the next
identity/payment step. Didit and Stripe requirements still apply independently.

Private account details use the existing `updateMyProfile` mutation. Public seller
details use `mySellerProfile` (authenticated owner only) and
`updateMySellerProfile`. The public mutation atomically updates display name,
seller type, bio, public phone, phone visibility, public location and business
details without changing `accounts.User`. The existing photo is shared across
the account, seller page and messages and is labelled as public in the editor.

`sellers.0008` adds separate public phone, location and bio fields. For existing
sellers it snapshots the phone, location and fallback name that their public
profile previously used; existing phone visibility settings still apply. It does
not copy the account bio, which was never exposed by the public seller API. New
sellers start with blank public contact/location fields and a generic fallback
display name. Copy buttons allow users to deliberately copy account phone or
location into the public form, and only saving that form publishes the values.
Later private account edits never synchronize into the public profile.

Deploy the backend and apply migrations **before** deploying the marketplace:

```sh
python manage.py migrate_release
python manage.py migrate --check
```

The backend startup script performs this migration step automatically when its
image default command is used. The marketplace's new owner query and public bio
field require this backend release. The admin app requires no changes.

Checks cover anonymous visibility, authenticated owner editing of hidden phone
values, field validation/atomicity, private/public isolation, migration snapshots,
optional buyer phone/location, legacy URL redirects and mobile layout.
