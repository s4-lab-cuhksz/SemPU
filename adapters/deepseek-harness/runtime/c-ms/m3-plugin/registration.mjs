export function normalizeRegistration(config){
  const paths=config.legacyPrerequisites
  if(paths===undefined)return {...config,legacyPrerequisites:[]}
  if(!Array.isArray(paths)||paths.some(p=>typeof p!=='string'||p.length===0)){
    throw new TypeError('Invalid DSH-SP registration: legacyPrerequisites must be an array of public paths')
  }
  return config
}
