import { createSlice, PayloadAction } from '@reduxjs/toolkit';

export interface AgentExecution {
  id: string;
  agentId: string;
  agentName: string;
  agentSpecialty: string;
  executionType: 'assessment' | 'analysis' | 'recommendation' | 'coordination' | 'query';
  status: 'running' | 'completed' | 'failed' | 'pending';
  startTime: string;
  endTime?: string;
  duration?: number;
  patientId?: string;
  patientName?: string;
  inputData: {
    query?: string;
    patientData?: any;
    context?: string;
  };
  outputData?: {
    result?: string;
    recommendations?: string[];
    confidence?: number;
    nextSteps?: string[];
  };
  errorMessage?: string;
  framework: 'autogen' | 'crewai';
  tokens?: {
    input: number;
    output: number;
    total: number;
  };
  cost?: number;
}

export interface AgentCommunication {
  id: string;
  timestamp: string;
  fromAgentId: string;
  fromAgentName: string;
  toAgentId?: string;
  toAgentName?: string;
  communicationType: 'request' | 'response' | 'broadcast' | 'handoff' | 'collaboration';
  message: string;
  context?: string;
  patientId?: string;
  relatedExecutionId?: string;
  priority: 'low' | 'medium' | 'high' | 'urgent';
  status: 'sent' | 'received' | 'processed' | 'failed';
}

interface AgentCommunicationState {
  executions: AgentExecution[];
  communications: AgentCommunication[];
  activeExecutions: string[];
  totalExecutions: number;
  isLoading: boolean;
  error: string | null;
  filters: {
    agentId?: string;
    status?: string;
    dateRange?: { start: string; end: string };
    executionType?: string;
  };
}

// Keep agent communication state in memory only to avoid persisting unencrypted PHI in browser localStorage.
const getDefaultState = (): AgentCommunicationState => ({
  executions: [],
  communications: [],
  activeExecutions: [],
  totalExecutions: 0,
  isLoading: false,
  error: null,
  filters: {}
});

const initialState: AgentCommunicationState = getDefaultState();

const agentCommunicationSlice = createSlice({
  name: 'agentCommunication',
  initialState,
  reducers: {
    addExecution: (state, action: PayloadAction<Omit<AgentExecution, 'id'>>) => {
      const execution: AgentExecution = {
        ...action.payload,
        id: `exec-${Date.now()}-${Math.random().toString(36).substr(2, 9)}`
      };
      state.executions.unshift(execution);
      if (execution.status === 'running' || execution.status === 'pending') {
        state.activeExecutions.push(execution.id);
      }
      state.totalExecutions += 1;
    },
    
    updateExecution: (state, action: PayloadAction<{ id: string; updates: Partial<AgentExecution> }>) => {
      const index = state.executions.findIndex(exec => exec.id === action.payload.id);
      if (index !== -1) {
        state.executions[index] = { ...state.executions[index], ...action.payload.updates };
        
        // Update active executions list
        if (action.payload.updates.status === 'completed' || action.payload.updates.status === 'failed') {
          state.activeExecutions = state.activeExecutions.filter(id => id !== action.payload.id);
        }
      }
    },
    
    addCommunication: (state, action: PayloadAction<Omit<AgentCommunication, 'id'>>) => {
      const communication: AgentCommunication = {
        ...action.payload,
        id: `comm-${Date.now()}-${Math.random().toString(36).substr(2, 9)}`
      };
      state.communications.unshift(communication);
    },
    
    updateCommunication: (state, action: PayloadAction<{ id: string; updates: Partial<AgentCommunication> }>) => {
      const index = state.communications.findIndex(comm => comm.id === action.payload.id);
      if (index !== -1) {
        state.communications[index] = { ...state.communications[index], ...action.payload.updates };
      }
    },
    
    setFilters: (state, action: PayloadAction<AgentCommunicationState['filters']>) => {
      state.filters = action.payload;
    },
    
    clearFilters: (state) => {
      state.filters = {};
    },
    
    setLoading: (state, action: PayloadAction<boolean>) => {
      state.isLoading = action.payload;
    },
    
    setError: (state, action: PayloadAction<string | null>) => {
      state.error = action.payload;
    },
    
    clearError: (state) => {
      state.error = null;
    },
    
    clearHistory: (state) => {
      state.executions = [];
      state.communications = [];
      state.activeExecutions = [];
      state.totalExecutions = 0;
    }
  },
});

export const {
  addExecution,
  updateExecution,
  addCommunication,
  updateCommunication,
  setFilters,
  clearFilters,
  setLoading,
  setError,
  clearError,
  clearHistory
} = agentCommunicationSlice.actions;

export default agentCommunicationSlice.reducer; 