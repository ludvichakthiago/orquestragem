def classify_state(started, finished, loaded):
    """
    Classifica o estado com base em timestamps e modelos carregados.

    Args:
        started: timestamp ou None quando o processo não começou ainda
        finished: timestamp de término (None se ainda não terminado)
        loaded: lista de modelos atualmente carregados

    Returns:
        Um das strings: "idle", "running", "reloading" ou "ready"
    """
    # idle: ambos timestamps são None
    if started is None and finished is None:
        return "idle"
    
    # running: started existe e finished é None ou anterior a started
    if started is not None and (finished is None or finished < started):
        return "running"
    
    # reloading: finished existe, finished >= started e gemma4:12b-worker-local não está em loaded
    if finished is not None and (started is None or finished >= started) and "gemma4:12b-worker-local" not in loaded:
        return "reloading"
    
    # ready: finished existe, Gemma está presente e started pode ser None (término válido)
    if finished is not None and "gemma4:12b-worker-local" in loaded:
        return "ready"
    
    # Caso inesperado (deve não ocorrer com a lógica acima)
    return "unknown"
