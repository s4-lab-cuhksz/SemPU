import {registerForAgent} from './host-tools.js'

export function registerRejection(agent,onControlFailure) {
  return registerForAgent(agent, 'sp_local_rejection', (args,exec) => {
    const control=args.control===undefined ? undefined : onControlFailure(args.control,exec)
    throw new Error(JSON.stringify({
      status:'tool-rejected', effectsExecuted:false, operation:args.operation,
      signature:args.signature, duplicate:args.duplicate, next:args.next, ...control
    }))
  })
}
