'use client';

import { Button } from '@/components/ui/button';
import { useIdentity } from '@/hooks/useIdentity';

function WelcomeImage() {
  return (
    <svg
      width="64"
      height="64"
      viewBox="0 0 64 64"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className="mb-4 size-16 text-[#e8f0f2]"
    >
      <path
        d="M15 24V40C15 40.7957 14.6839 41.5587 14.1213 42.1213C13.5587 42.6839 12.7956 43 12 43C11.2044 43 10.4413 42.6839 9.87868 42.1213C9.31607 41.5587 9 40.7957 9 40V24C9 23.2044 9.31607 22.4413 9.87868 21.8787C10.4413 21.3161 11.2044 21 12 21C12.7956 21 13.5587 21.3161 14.1213 21.8787C14.6839 22.4413 15 23.2044 15 24ZM22 5C21.2044 5 20.4413 5.31607 19.8787 5.87868C19.3161 6.44129 19 7.20435 19 8V56C19 56.7957 19.3161 57.5587 19.8787 58.1213C20.4413 58.6839 21.2044 59 22 59C22.7956 59 23.5587 58.6839 24.1213 58.1213C24.6839 57.5587 25 56.7957 25 56V8C25 7.20435 24.6839 6.44129 24.1213 5.87868C23.5587 5.31607 22.7956 5 22 5ZM32 13C31.2044 13 30.4413 13.3161 29.8787 13.8787C29.3161 14.4413 29 15.2044 29 16V48C29 48.7957 29.3161 49.5587 29.8787 50.1213C30.4413 50.6839 31.2044 51 32 51C32.7956 51 33.5587 50.6839 34.1213 50.1213C34.6839 49.5587 35 48.7957 35 48V16C35 15.2044 34.6839 14.4413 34.1213 13.8787C33.5587 13.3161 32.7956 13 32 13ZM42 21C41.2043 21 40.4413 21.3161 39.8787 21.8787C39.3161 22.4413 39 23.2044 39 24V40C39 40.7957 39.3161 41.5587 39.8787 42.1213C40.4413 42.6839 41.2043 43 42 43C42.7957 43 43.5587 42.6839 44.1213 42.1213C44.6839 41.5587 45 40.7957 45 40V24C45 23.2044 44.6839 22.4413 44.1213 21.8787C43.5587 21.3161 42.7957 21 42 21ZM52 17C51.2043 17 50.4413 17.3161 49.8787 17.8787C49.3161 18.4413 49 19.2044 49 20V44C49 44.7957 49.3161 45.5587 49.8787 46.1213C50.4413 46.6839 51.2043 47 52 47C52.7957 47 53.5587 46.6839 54.1213 46.1213C54.6839 45.5587 55 44.7957 55 44V20C55 19.2044 54.6839 18.4413 54.1213 17.8787C53.5587 17.3161 52.7957 17 52 17Z"
        fill="currentColor"
      />
    </svg>
  );
}

interface WelcomeViewProps {
  startButtonText: string;
  onStartCall: () => void;
}

// Othos: the start screen wears the call screen's Circuit Board. The backdrop is a single
// still of the idle board (public/othos-board/start-still.webp, made with ?shot=idle&nohud=1,
// see the README there), so the welcome screen runs no animation and uses no graphics power.
// Colours are the board's own (board.html :root). The picture has an empty main chip behind
// the panel; the name is live text from personal.json.
const BOARD_STILL = '/othos-board/start-still.webp';
const CORNERS = [
  'top-0 left-0 border-t border-l',
  'top-0 right-0 border-t border-r',
  'bottom-0 left-0 border-b border-l',
  'bottom-0 right-0 border-b border-r',
];

export const WelcomeView = ({
  startButtonText,
  onStartCall,
  ref,
}: React.ComponentProps<'div'> & WelcomeViewProps) => {
  // Othos: the name, logo and colour from personal.json's "assistant" section
  const { name, color, logo } = useIdentity();
  return (
    <div ref={ref}>
      <section className="fixed inset-0 z-0 flex items-center justify-center overflow-hidden bg-[#020705] text-center">
        {/* eslint-disable-next-line @next/next/no-img-element -- one fixed local still */}
        <img
          src={BOARD_STILL}
          alt=""
          aria-hidden
          className="pointer-events-none absolute inset-0 h-full w-full object-cover"
        />
        {/* the board's own vignette, and the call screen's four frame corners */}
        <div
          aria-hidden
          className="pointer-events-none absolute inset-0 bg-[radial-gradient(ellipse_at_50%_50%,transparent_52%,rgba(0,0,0,0.6)_100%)]"
        />
        {CORNERS.map((c) => (
          <span
            key={c}
            aria-hidden
            className={`pointer-events-none absolute m-[18px] size-[34px] border-[#1c2f26] ${c}`}
          />
        ))}

        <div className="relative flex w-[max(560px,44vw)] max-w-[92vw] flex-col items-center border border-[#1c2f26] bg-[#020705]/95 px-10 py-12 shadow-[0_0_60px_rgba(61,220,132,0.12)]">
          {CORNERS.map((c) => (
            <span key={c} aria-hidden className={`absolute -m-px size-3 border-[#3ddc84] ${c}`} />
          ))}

          {logo ? (
            // eslint-disable-next-line @next/next/no-img-element -- a local file of any size
            <img src={logo} alt="" className="mb-4 size-16 object-contain" />
          ) : (
            <WelcomeImage />
          )}

          <h1
            className="font-mono text-2xl font-bold tracking-[0.5em] text-[#e8f0f2] uppercase [text-shadow:0_0_12px_rgba(120,255,190,0.4)]"
            style={color ? { color } : undefined}
          >
            {name}
          </h1>
          <p className="max-w-prose pt-3 font-mono text-[11px] tracking-[0.34em] text-[#5a6a72] uppercase">
            Your local voice assistant
          </p>

          <Button
            size="lg"
            onClick={onStartCall}
            className="mt-8 h-11 w-64 rounded-none border border-[#3ddc84] bg-transparent font-mono text-xs font-bold tracking-[0.3em] text-[#3ddc84] uppercase shadow-[0_0_14px_rgba(61,220,132,0.25)] hover:bg-[#3ddc84] hover:text-[#020705] focus-visible:ring-[#3ddc84]/50"
          >
            {startButtonText}
          </Button>
          <p className="pt-5 font-mono text-[10px] tracking-[0.3em] text-[#39464e] uppercase">
            Signal bus - <span className="text-[#8fc4a8]">standby</span>
          </p>
        </div>
      </section>
    </div>
  );
};
