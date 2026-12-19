import { ReactNode, useEffect, useRef } from 'react';
import { toast as sonnerToast } from 'sonner';
import { useAgent, useSessionContext } from '@livekit/components-react';
import { WarningIcon } from '@phosphor-icons/react';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';

interface ToastProps {
  title: ReactNode;
  description: ReactNode;
}

function toastAlert(toast: ToastProps) {
  const { title, description } = toast;

  return sonnerToast.custom(
    (id) => (
      <Alert onClick={() => sonnerToast.dismiss(id)} className="bg-accent w-full md:w-[364px]">
        <WarningIcon weight="bold" />
        <AlertTitle>{title}</AlertTitle>
        {description && <AlertDescription>{description}</AlertDescription>}
      </Alert>
    ),
    { duration: 10_000 }
  );
}

// Othos hangs up by closing the room, and the page can hear "the agent left" just before it hears the call has
// ended (Dec 17 call: a voice goodbye showed "Agent left the room unexpectedly"). So wait a moment first: a call
// that ends by itself drops the notice, a real failure still shows it.
const FAILURE_WAIT_MS = 1_500;

export function useAgentErrors() {
  const agent = useAgent();
  const { isConnected, end } = useSessionContext();
  const failed = isConnected && agent.state === 'failed';
  // read when the wait is over, so a re-render doesn't start the wait again
  const latest = useRef({ agent, end });
  useEffect(() => {
    latest.current = { agent, end };
  });

  useEffect(() => {
    if (!failed) return;

    const timer = setTimeout(() => {
      const reasons = latest.current.agent.failureReasons ?? [];

      toastAlert({
        title: 'Session ended',
        description: (
          <>
            {reasons.length > 1 && (
              <ul className="list-inside list-disc">
                {reasons.map((reason) => (
                  <li key={reason}>{reason}</li>
                ))}
              </ul>
            )}
            {reasons.length === 1 && <p className="w-full">{reasons[0]}</p>}
            <p className="w-full">Check that the Othos agent is running, then start a new call.</p>
          </>
        ),
      });

      latest.current.end();
    }, FAILURE_WAIT_MS);

    return () => clearTimeout(timer);
  }, [failed]);
}
