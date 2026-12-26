import { LegalPage } from "@/components/legal-page";

export default function PrivacyPage() {
  return (
    <LegalPage title="Privacy Policy" lastUpdated="December 26, 2026">
      <h2>1. Our Commitment to Privacy</h2>
      <p>
        A personal AI assistant should know enough about you to be useful, and
        no more should leave your account. Keeping your information private is
        ongoing engineering work for us — not a marketing claim. We invest in
        our PII redaction pipeline (Section 5), access controls, and data
        minimization practices on a continuing basis, and we commit to
        continuing to do so for as long as we operate the service.
      </p>

      <h2>2. Data We Collect</h2>
      <p>We collect the following information when you use Neighborhood United:</p>
      <ul>
        <li>
          <strong>Account information</strong> — email address and display name
          provided during registration.
        </li>
        <li>
          <strong>Messaging channel identifier</strong> — if you connect a
          messaging channel, we store its account identifier to link your
          account and deliver AI assistant messages.
        </li>
        <li>
          <strong>Usage metrics</strong> — message counts and feature usage to
          monitor service health and enforce usage limits.
        </li>
        <li>
          <strong>Payment information</strong> — processed and stored by Stripe,
          or by Apple if you subscribe through the App Store in our iOS app. We
          do not store your credit card details directly.
        </li>
      </ul>

      <h2>3. How We Use Your Data</h2>
      <ul>
        <li>To provide and maintain the AI assistant service.</li>
        <li>
          To process subscription payments through Stripe or the Apple App
          Store.
        </li>
        <li>
          To communicate with you about your account, billing, and service
          updates.
        </li>
        <li>To monitor and improve service quality and reliability.</li>
      </ul>

      <h2>4. Third-Party Sharing</h2>
      <p>
        We share data with the following third parties only as necessary to
        operate the service:
      </p>
      <ul>
        <li>
          <strong>Stripe</strong> — receives your email and payment details for
          subscription billing.
        </li>
        <li>
          <strong>Messaging providers</strong> — if you connect a messaging
          channel, its provider receives the messages you send and delivers
          your assistant&apos;s responses.
        </li>
        <li>
          <strong>AI model providers</strong> (OpenRouter, Anthropic, and
          others) — receive prompts composed from your messages, files you send,
          and relevant workspace context (notes, tasks, calendar events, tool
          results) needed to generate useful responses. Many personal details
          are replaced with placeholders before sending, but not all of them —
          see Section 5 below. Each provider processes received data according
          to its own usage policies.
        </li>
        <li>
          <strong>Google</strong> — if you use guided meditations, Google&apos;s
          Gemini service receives the meditation text to turn it into speech.
          Google may keep that text for a limited time.
        </li>
        <li>
          <strong>Brave Search</strong> — when your assistant searches the web,
          Brave receives the search terms and may keep them for a limited time.
        </li>
        <li>
          <strong>Apple</strong> — if you subscribe through the App Store in our
          iOS app, Apple processes the payment. If you use the iOS app without a
          subscription, Apple Intelligence generates the assistant&apos;s
          replies, which can involve Apple&apos;s Private Cloud Compute — see
          Section 6 below.
        </li>
        <li>
          <strong>Microsoft Azure</strong> — hosts our infrastructure. Data is
          stored on Azure servers.
        </li>
      </ul>
      <p>
        We do not sell your personal data to advertisers or other third parties.
      </p>

      <h3>Zero data retention with OpenRouter</h3>
      <p>
        We reach most AI models through OpenRouter. The text requests we send
        through it, for chat, background tasks and search over your notes,
        require zero data retention (ZDR). This means OpenRouter may only pass
        them to AI providers that do not store your prompts or the responses,
        and that do not train on them. Two cases work differently:
      </p>
      <ul>
        <li>
          <strong>Voice messages</strong> are turned into text by a separate
          OpenRouter service that this setting does not control.
        </li>
        <li>
          <strong>Your own AI account.</strong> If you connect one, such as
          Anthropic, that provider&apos;s terms with you apply instead.
        </li>
      </ul>

      <h2>5. PII Redaction Before AI Processing</h2>
      <p>
        Before our servers send text to AI model providers, we run an automated
        detection step that replaces personal details with typed placeholders
        (e.g. <code>[PERSON_1]</code>, <code>[EMAIL_ADDRESS_2]</code>). It
        applies to the messages you send your assistant and to the workspace
        context it reads, such as your journal entries, tasks and calendar
        events. The categories we look for include names, email addresses, phone
        numbers, postal addresses, dates of birth, payment card numbers, bank
        account and IBAN numbers, government ID, tax and social security
        numbers, health plan and medical record numbers, IP addresses, and
        passwords.
      </p>

      <h3>What is not replaced</h3>
      <ul>
        <li>
          <strong>Files, photos and voice messages.</strong> When you send your
          assistant a document, a photo or a voice message, the AI provider
          receives its contents as they are. Please don&apos;t send a file with
          details you would not want an AI provider to process.
        </li>
        <li>
          <strong>Some details in email and calendar results.</strong> If you
          connect an email or calendar account, names and street addresses that
          are new to your assistant may be sent as they appear.
        </li>
        <li>
          <strong>Your own name</strong>, so your assistant can address you.
        </li>
        <li>
          <strong>Details your assistant needs to understand you</strong>, such
          as employers, health conditions, and amounts of money.
        </li>
      </ul>

      <h3>How detection works</h3>
      <p>
        Detection runs entirely on our servers — no third-party redaction
        service receives your data. We combine two methods: a{" "}
        <a
          href="https://huggingface.co/LiquidAI/LFM2.5-Encoder-350M-PII-Detector"
          target="_blank"
          rel="noopener noreferrer"
        >
          publicly available machine learning model
        </a>{" "}
        that reads context to distinguish personal details from coincidental
        matches (e.g. &ldquo;Jordan&rdquo; the country vs. a person), and fixed
        rules that catch payment card numbers, IBANs, email addresses, phone
        numbers, and ID or account numbers that are named in the text (e.g.
        &ldquo;account number&rdquo; followed by the number).
      </p>

      <h3>Limitations</h3>
      <p>
        No automated PII detector is perfect. Our model performs well on common
        PII formats but may miss unusual formats, transliterated names, niche
        identifier schemes, or PII embedded in code or structured data. If the
        model is temporarily unavailable, your message is still sent with only
        the fixed rules applied, so names and addresses may not be replaced. The
        redaction layer is a meaningful reduction in third-party data
        exposure, not a guarantee that no PII will ever reach an AI provider.
      </p>

      <h3>Rehydration of responses</h3>
      <p>
        Because personal details are replaced with placeholders before reaching
        the model, the model&apos;s responses come back with those same
        placeholders. To restore responses to readable form (your contacts&apos;
        real names instead of <code>[PERSON_1]</code>) before they&apos;re
        delivered to you, we maintain a per-user placeholder-to-value mapping
        in our database. This mapping is scoped to your account and is deleted
        when you delete your account.
      </p>

      <h2>6. Free Chat with Apple Intelligence</h2>
      <p>
        If you use the Neighborhood United iOS app without a subscription, the
        in-app assistant&apos;s replies are generated by Apple Intelligence
        rather than by the AI model providers our servers use.
      </p>

      <h3>When Private Cloud Compute is used</h3>
      <p>
        In Automatic mode, on supported devices, replies can be generated on
        Apple&apos;s Private Cloud Compute. With every such reply, the following
        is sent to Private Cloud Compute:
      </p>
      <ul>
        <li>
          <strong>Your message</strong> and the recent conversation.
        </li>
        <li>
          <strong>A summary of your account</strong>. It can include your
          profile (name, home city, time zone, language and interests), your
          North Star, goals, tasks, recent journal entries, mood and
          mindfulness, finances, workouts and health data, your current
          location if you share it, calendar events and reminders, recent
          lessons, neighbors and shared projects if you use them, patterns your
          assistant has noticed, a summary of your earlier chats with your
          assistant, and recent reminders it sent you.
        </li>
      </ul>
      <p>
        Anything the assistant looks up to answer is sent as well. This can
        include your journal entries, documents, tasks, goals, insights, finance
        accounts and summaries, workouts, calendar events on your device, place
        searches, and a location you choose to share.
      </p>
      <p>
        If you connect Apple Health, the summary can include the data the app
        syncs from it: your workouts (with heart rate, calories, distance and
        elevation), sleep, resting heart rate and body weight.
      </p>
      <p>
        The PII redaction in Section 5 is applied by our servers to prompts they
        send to AI model providers. It is not applied to free chat, so this
        information is sent to Apple as it appears in your account.
      </p>
      <p>
        Apple states that data sent to Private Cloud Compute is used only to
        fulfill your request, is not retained after the response is returned,
        and is not accessible to Apple. See{" "}
        <a
          href="https://security.apple.com/blog/private-cloud-compute/"
          target="_blank"
          rel="noopener noreferrer"
        >
          Apple&apos;s description of Private Cloud Compute
        </a>
        .
      </p>

      <h3>When nothing is sent to Apple</h3>
      <p>
        In Private mode, or when Private Cloud Compute is unavailable, the reply
        is generated by Apple Intelligence on your device, and nothing is sent
        to Apple to generate it. Siri requests on the free tier are answered on
        your device only.
      </p>

      <h3>Free chats are saved to your account</h3>
      <p>
        Your free chats (your messages and the replies) are saved to your
        Neighborhood United account, like any other chat, so they are still
        there if you subscribe.
      </p>

      <h2>7. Data Retention</h2>
      <p>
        We retain your account data for as long as you keep your account. If
        you cancel your subscription and request account deletion, we will
        delete your personal data within 30 days, except where retention is
        required by law or for legitimate business purposes (e.g., billing
        records).
      </p>

      <h2>8. Cookies & Local Storage</h2>
      <p>
        We use browser local storage to store authentication tokens (JWT) for
        session management. We do not use tracking cookies, advertising cookies,
        or third-party analytics trackers.
      </p>

      <h2>9. Your Rights</h2>
      <p>You have the right to:</p>
      <ul>
        <li>
          <strong>Access</strong> your personal data — contact us to request a
          copy of the data we hold about you.
        </li>
        <li>
          <strong>Correct</strong> inaccurate data — update your display name
          and email through your account settings.
        </li>
        <li>
          <strong>Delete</strong> your data — request account deletion by
          contacting us at the email below.
        </li>
      </ul>

      <h2>10. Security</h2>
      <p>
        We use industry-standard security measures including encrypted
        connections (HTTPS/TLS), secure authentication tokens, and access
        controls. However, no method of transmission over the internet is 100%
        secure, and we can&apos;t guarantee absolute security.
      </p>

      <h2>11. Children&apos;s Privacy</h2>
      <p>
        Neighborhood United is not intended for use by anyone under the age of 13. We do
        not knowingly collect personal information from children under 13. If we
        become aware that we have collected data from a child under 13, we will
        take steps to delete it promptly.
      </p>

      <h2>12. Changes to This Policy</h2>
      <p>
        We may update this privacy policy from time to time. If we make material
        changes, we will notify you via email or through the service.
      </p>

      <h2>13. Contact</h2>
      <p>
        For privacy-related questions or requests, contact us at{" "}
        <a href="mailto:mj@bywayofmj.com">mj@bywayofmj.com</a>.
      </p>
    </LegalPage>
  );
}
