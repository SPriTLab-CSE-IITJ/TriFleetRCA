# Service targetPort wrong
Symptoms: endpoints exist but callers get connection refused; Service targetPort does not match the container port.
Fix: set targetPort to the port the container listens on.
