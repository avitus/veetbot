import type { Metadata } from "next";
import Image from "next/image";
import Link from "next/link";
import type { ReactNode } from "react";
import { SiteFooter, SiteHeader } from "./components/SiteChrome";

export const metadata: Metadata = {
  title: { absolute: "Veetbot | Your personal AI assistant" },
  description:
    "Ask Veetbot to turn your vacation clips into a highlight reel, put together a morning news briefing, or find the right attachment for a reply. See how a personal AI assistant fits into everyday life.",
  alternates: { canonical: "/" },
};

function Icon({ children }: { children: ReactNode }) {
  return (
    <svg
      viewBox="0 0 24 24"
      width="24"
      height="24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {children}
    </svg>
  );
}

const features = [
  {
    title: "Which charges keep coming back?",
    body: "Give Veetbot access to the transactions you want to review. It can group recurring charges by merchant so you can see which subscriptions are still worth paying for.",
    icon: (
      <Icon>
        <rect x="3" y="5" width="18" height="14" rx="2" />
        <path d="M3 10h18M6 15h4" />
      </Icon>
    ),
  },
  {
    title: "What’s worth reading this morning?",
    body: "Pick a topic and the sources you follow. Ask for a short morning briefing with links to the stories you want to read in full.",
    icon: (
      <Icon>
        <circle cx="12" cy="12" r="4" />
        <path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" />
      </Icon>
    ),
  },
  {
    title: "What does that dashboard light mean?",
    body: "Save your car’s manual and describe the light. Veetbot can look up the relevant passage, explain it in plain English and show you where to read more.",
    icon: (
      <Icon>
        <path d="M3 4q5-1 9 2 4-3 9-2v14q-5-1-9 2-4-3-9-2zM12 6v14" />
      </Icon>
    ),
  },
  {
    title: "When can we meet next week?",
    body: "Connect Google Calendar and ask which afternoons are free on the calendars you choose to share. Pick a time and ask Veetbot to draft the reply.",
    icon: (
      <Icon>
        <rect x="3" y="5" width="18" height="16" rx="2" />
        <path d="M7 3v4M17 3v4M3 10h18" />
      </Icon>
    ),
  },
  {
    title: "Who’s playing jazz this weekend?",
    body: "Tell Veetbot which town to look in and what you like to hear. It can check venue listings and bring back a few shows with times and links.",
    icon: (
      <Icon>
        <path d="M9 17V6l11-3v11M9 9l11-3" />
        <ellipse cx="6" cy="18" rx="3" ry="2.5" />
        <ellipse cx="17" cy="15" rx="3" ry="2.5" />
      </Icon>
    ),
  },
  {
    title: "Which clips belong in the highlight reel?",
    body: "Choose a footage folder on your paired Mac and describe the moments you want. You can close the chat while Veetbot prepares a preview, then come back to review the cut.",
    icon: (
      <Icon>
        <rect x="3" y="4" width="18" height="16" rx="2" />
        <path d="m10 9 5 3-5 3z" />
      </Icon>
    ),
  },
] as const;

const steps = [
  {
    title: "Bring the details",
    body: "Start a chat on your iPhone, iPad or Mac. Tell Veetbot what matters to you, or give it a file to work from. You choose which accounts to connect.",
  },
  {
    title: "Shape the answer",
    body: "Ask a follow-up just as you would in conversation. Try “only show me Friday nights” or “remember that I prefer the early set.” You can review, change or delete saved memories.",
  },
  {
    title: "Ask for it again on Friday",
    body: "Ask for a reminder or a regular check-in. Choose the day, the time and what to include. If your week changes, you can move it or cancel it in chat.",
  },
] as const;

export default function Home() {
  return (
    <main>
      <SiteHeader />

      <section className="hero shell" aria-labelledby="hero-title">
        <div className="hero-copy">
          <p className="label">Your personal AI assistant</p>
          <h1 id="hero-title">
            Start with a question.
            <em>Make it a routine.</em>
          </h1>
          <p className="hero-lede">
            Pick a folder of vacation clips on a Mac set up for Final Cut, and ask
            Veetbot to turn your favorite moments into a short movie. You can
            also hand it a regular job, like rounding up the news you want to
            read each morning.
          </p>
          <div className="hero-actions">
            <a className="button button-primary" href="#features">
              Explore everyday examples
            </a>
            <a className="button button-secondary" href="#how">
              How it works
            </a>
          </div>
        </div>

        <figure className="chat-card" aria-label="An example conversation with Veetbot">
          <div className="chat-header">
            <Image src="/veetbot-icon.svg" width={36} height={36} alt="" />
            <div>
              <strong>Veetbot</strong>
              <small>Example conversation</small>
            </div>
          </div>
          <div className="chat-thread">
            <p className="bubble bubble-you">Can you turn these vacation clips into a one-minute highlight reel for the family?</p>
            <div className="bubble bubble-veetbot">
              <p>Here’s a first cut. It opens with the ferry pulling away and ends with everyone jumping off the dock.</p>
            </div>
            <p className="bubble bubble-you">Keep the sound when we hit the water! You can shorten the ferry ride.</p>
            <div className="bubble bubble-veetbot">
              <p>I trimmed the ferry ride and kept the splash and the laughter. The new cut is ready to preview.</p>
            </div>
          </div>
        </figure>
      </section>

      <section className="features shell" id="features" aria-labelledby="features-title">
        <div className="section-intro">
          <p className="label">What it does</p>
          <h2 id="features-title">What would you ask?</h2>
          <p>
            A few questions drawn from everyday life with Veetbot, with personal details changed.
          </p>
        </div>
        <div className="feature-grid">
          {features.map((feature) => (
            <article className="feature" key={feature.title}>
              <span className="feature-icon">{feature.icon}</span>
              <h3>{feature.title}</h3>
              <p>{feature.body}</p>
            </article>
          ))}
        </div>
      </section>

      <section className="how shell" id="how" aria-labelledby="how-title">
        <div className="section-intro">
          <p className="label">How it works</p>
          <h2 id="how-title">From one question to a weekly habit.</h2>
        </div>
        <ol className="steps">
          {steps.map((step, index) => (
            <li key={step.title}>
              <span className="step-number" aria-hidden="true">{index + 1}</span>
              <h3>{step.title}</h3>
              <p>{step.body}</p>
            </li>
          ))}
        </ol>
      </section>

      <section className="gmail shell" id="gmail" aria-labelledby="gmail-title">
        <div className="gmail-panel">
          <div>
            <p className="label label-light">Works with Gmail</p>
            <h2 id="gmail-title">“Can you send me that file again?”</h2>
          </div>
          <div className="gmail-copy">
            <p>
              Connect Gmail and Veetbot can bring important messages to the
              top. When someone asks for a file from last week’s meeting, it can
              check the meeting date on a connected calendar, find the file in
              earlier mail and attach it to a draft in your voice. You review the
              reply and its attachments before sending. You can disconnect Gmail anytime.
            </p>
            <ul className="pill-list" aria-label="What Veetbot can do with Gmail">
              <li>Sort &amp; summarize</li>
              <li>Draft replies</li>
              <li>Send when you say so</li>
            </ul>
            <Link className="text-link" href="/privacy">
              How Veetbot handles your data <span aria-hidden="true">→</span>
            </Link>
          </div>
        </div>
      </section>

      <section className="closing shell" aria-labelledby="closing-title">
        <Image src="/veetbot-icon.svg" width={64} height={64} alt="" />
        <h2 id="closing-title">What would you hand off next?</h2>
        <p>We’re building toward an assistant you can teach the way you’d teach a person. Show it how you like a job done today, and spend a little less time explaining it the next time around.</p>
      </section>

      <SiteFooter />
    </main>
  );
}
