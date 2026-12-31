"use client";

import Link from "next/link";
import { useSyncExternalStore } from "react";

import { AppStoreBadge } from "@/components/app-store-badge";
import { isLoggedIn } from "@/lib/auth";
import { stashInviteToken } from "@/lib/invite-token";
import { getErrorMessage, isNotFoundError } from "@/lib/errors";
import { useClaimFriendInviteMutation, useFriendInviteQuery } from "@/lib/queries";

import s from "./page.module.css";

function subscribe(callback: () => void) {
  window.addEventListener("popstate", callback);
  window.addEventListener("storage", callback);
  window.addEventListener("focus", callback);
  return () => {
    window.removeEventListener("popstate", callback);
    window.removeEventListener("storage", callback);
    window.removeEventListener("focus", callback);
  };
}

// SWA serves this one exported page for /friends/invite/*, preserving the URL.
// There is no dynamic Next route, so useParams cannot supply the token. Read
// the browser path after hydration to keep the exported loading shell stable.
function browserPath() { return window.location.pathname; }
function serverPath() { return ""; }
function serverLoggedIn() { return false; }

export default function FriendInvitePage() {
  const pathname = useSyncExternalStore(subscribe, browserPath, serverPath);
  const loggedIn = useSyncExternalStore(subscribe, isLoggedIn, serverLoggedIn);
  const token = pathname.match(/^\/friends\/invite\/([A-Za-z0-9_-]+)\/?$/)?.[1] ?? null;
  return <Invite key={token} token={token} ready={!!pathname} loggedIn={loggedIn} />;
}

function Invite({ token, ready, loggedIn }: { token: string | null; ready: boolean; loggedIn: boolean }) {
  const invite = useFriendInviteQuery(token);
  const claim = useClaimFriendInviteMutation(token ?? "");
  const data = invite.data;
  const group = data?.circle ?? null;
  const joinedId = claim.data && "circle_id" in claim.data ? claim.data.circle_id : null;
  const full = !!group && group.spots_left === 0;
  // Every way out of this page may create an account, so each carries the invite.
  const carry = () => { if (token) stashInviteToken(token); };
  const invalid = (ready && !token) || data?.valid === false || isNotFoundError(invite.error);
  const loading = !ready || (!!token && invite.isPending);
  const name = data?.inviter_display_name || data?.inviter_handle || "Your neighbor";
  const hue = Number.isFinite(data?.inviter_hue) ? data!.inviter_hue : 145;

  return (
    <section className={s.screen} aria-labelledby="invite-heading">
      <header className={s.header}>
        <Link href="/" className={s.wordmark}>NBHD</Link>
        <span className={s.label}>A neighborly invitation</span>
      </header>
      <div className={s.frame}>
        <aside className={s.margin} aria-hidden="true">
        </aside>
        <div className={s.content} aria-live="polite" aria-busy={loading}>
          {claim.isSuccess ? (
            <>
              <p className={s.label}>{group ? "Joined" : "Connected"}</p>
              <h1 id="invite-heading">{group ? `You're in ${group.name}.` : `You're neighbors with ${name}.`}</h1>
              <Link href={joinedId ? `/friends/circle?id=${joinedId}` : "/friends"} className={s.primary}>{group ? "Open the circle" : "Go to your neighborhood"}</Link>
            </>
          ) : loading ? (
            <>
              <p className={s.label}>One moment</p>
              <h1 id="invite-heading">Opening your invitation.</h1>
              <p role="status">Loading invite…</p>
            </>
          ) : full ? (
            <>
              <p className={s.label}>Circle full</p>
              <h1 id="invite-heading">{group!.name} has no places left.</h1>
              <p>Ask {name} if a place opens up.</p>
              <Link href="/" className={s.secondary}>Go to NBHD home</Link>
            </>
          ) : invalid ? (
            <>
              <p className={s.label}>Invitation unavailable</p>
              <h1 id="invite-heading">This invite has expired or already been used.</h1>
              <Link href="/" className={s.secondary}>Go to NBHD home</Link>
            </>
          ) : invite.isError ? (
            <>
              <h1 id="invite-heading">We couldn&apos;t open this invitation.</h1>
              <p role="alert">{getErrorMessage(invite.error)}</p>
              <button className={s.primary} onClick={() => void invite.refetch()} disabled={invite.isFetching}>
                {invite.isFetching ? "Trying again…" : "Try again"}
              </button>
            </>
          ) : data ? (
            <>
              <span className={s.avatar} style={{ backgroundColor: `hsl(${hue} 35% 78%)` }} aria-hidden="true">
                {name.slice(0, 1).toUpperCase()}
              </span>
              <h1 id="invite-heading">
                {group ? (
                  <>
                    <strong>{name}</strong> invited you to join <strong>{group.name}</strong>
                  </>
                ) : (
                  <>
                    <strong>{name}</strong> <span className={s.handle}>(@{data.inviter_handle})</span> wants to be your neighbor
                  </>
                )}
              </h1>
              {group ? (
                <p>
                  A circle is a small group on NBHD, and this one has {group.spots_left === 1 ? "1 place left" : `${group.spots_left} places left`}. Members see each other&apos;s names and what they share in the circle.
                </p>
              ) : null}
              {loggedIn ? (
                <div className={s.actions}>
                  <button className={s.primary} onClick={() => claim.mutate()} disabled={claim.isPending}>
                    {claim.isPending ? (group ? "Joining…" : "Accepting…") : group ? "Join the circle" : "Accept"}
                  </button>
                  {claim.isError && <p role="alert">{getErrorMessage(claim.error)}</p>}
                </div>
              ) : (
                <div className={s.actions}>
                  <p>NBHD is a private AI assistant with a place for neighbors and groups. You need an account to {group ? "join" : "accept"}, and it starts with a 30-day free trial.</p>
                  <Link className={s.primary} onClick={carry} href={`/signup?invite=${token}`}>
                    Create an account
                  </Link>
                  <Link className={s.secondary} onClick={carry} href={`/login?next=${encodeURIComponent(`/friends/invite/${token}`)}`}>
                    I have an account: sign in
                  </Link>
                  <div>
                    <p className={s.label}>Prefer the iPhone app?</p>
                    <p>Sign up in the app, then open this link again.</p>
                    <AppStoreBadge height={48} className={s.badge} />
                  </div>
                </div>
              )}
            </>
          ) : null}
          <div className={s.rule} aria-hidden="true"><i /><i /><i /><i /><i /></div>
        </div>
      </div>
    </section>
  );
}
