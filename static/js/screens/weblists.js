// Discover's web lists: RetroFlix list pages imported into the catalogue.
// An admin pastes a list's address; the server downloads every page of it in
// the background (the catalogue job) and merges its films into Discover,
// where the list is a Topic. Everyone else never sees the button.
const WebListsScreen = {
  timer: null,
  lists: [],

  init( me ) {
    this.me = me;
    const allowed = App.isAdmin( me ) && !Acting.readOnly();
    Dom.show( Dom.get( "discover-weblists-button" ) , allowed );
    if ( !allowed ) return;
    const modal = Dom.get( "weblists-modal" );
    modal.addEventListener( "show.bs.modal" , () => this.poll() );
    modal.addEventListener( "hidden.bs.modal" , () => window.clearTimeout( this.timer ) );
    Dom.get( "weblists-form" ).addEventListener( "submit" , ( event ) => {
      event.preventDefault();
      this.importList();
    } );
  },

  async poll() {
    window.clearTimeout( this.timer );
    let data;
    try {
      data = await Api.request( "/api/discover/lists" );
    } catch ( error ) {
      Dom.toast( error.message , "error" );
      return;
    }
    const wasRunning = this.running;
    this.render( data );
    // A download just finished: Discover's topics and films changed.
    if ( wasRunning && !this.running ) this.catalogueChanged();
    if ( this.running && Dom.get( "weblists-modal" ).classList.contains( "show" ) ) {
      this.timer = window.setTimeout( () => this.poll() , 2000 );
    }
  },

  message( error ) {
    return I18n.get( "weblists." + error.message ) || error.message;
  },

  async importList() {
    const input = Dom.get( "weblists-url" );
    const url = input.value.trim();
    if ( !url ) return;
    try {
      const data = await Api.post( "/api/discover/lists" , { url: url } );
      input.value = "";
      this.after( data , url );
    } catch ( error ) {
      Dom.toast( this.message( error ) , "error" );
    }
  },

  async refresh( entry ) {
    try {
      this.after( await Api.post( "/api/discover/lists/" + encodeURIComponent( entry.id ) + "/refresh" , {} ) , entry.label || entry.url );
    } catch ( error ) {
      Dom.toast( this.message( error ) , "error" );
    }
  },

  after( data , label ) {
    Dom.toast( data.started ? I18n.fill( "weblists.started" , { label: label } ) : I18n.get( "weblists.busy" ) , data.started ? "info" : "warning" );
    this.render( data );
    this.timer = window.setTimeout( () => this.poll() , 1500 );
  },

  async remove( entry ) {
    const label = entry.label || entry.url;
    const element = Dom.get( "weblists-modal" );
    const modal = bootstrap.Modal.getOrCreateInstance( element );
    modal.hide();
    const sure = await Dom.confirm( I18n.fill( "weblists.remove_confirm" , { label: label } ) );
    modal.show();
    if ( !sure ) return;
    try {
      this.render( await Api.post( "/api/discover/lists/" + encodeURIComponent( entry.id ) + "/delete" , {} ) );
      Dom.toast( I18n.fill( "weblists.removed" , { label: label } ) , "success" );
      this.catalogueChanged();
    } catch ( error ) {
      Dom.toast( this.message( error ) , "error" );
    }
  },

  show( entry ) {
    bootstrap.Modal.getOrCreateInstance( Dom.get( "weblists-modal" ) ).hide();
    window.location.hash = "#discover?topic=" + encodeURIComponent( entry.id );
  },

  // Discover read its topics once; make it read them again.
  catalogueChanged() {
    DiscoverScreen.meta = null;
    if ( Nav.screen() === "discover" ) DiscoverScreen.load( false );
  },

  render( data ) {
    this.lists = data.lists || [];
    const job = data.harvest || {};
    this.running = Boolean( job.running );
    const status = Dom.get( "weblists-status" );
    const text = job.running
      ? I18n.fill( "weblists.running" , { what: job.current || "" , done: job.done || 0 , total: job.total || "?" } )
      : ( job.note ? I18n.fill( "weblists.finished" , { note: job.note } ) : "" );
    Dom.text( status , text );
    Dom.show( status , Boolean( text ) );
    const box = Dom.get( "weblists-list" );
    Dom.clear( box );
    Dom.show( Dom.get( "weblists-empty" ) , !this.lists.length );
    this.lists.forEach( ( entry ) => {
      const facts = [ I18n.fill( "weblists.films" , { n: ( entry.films || 0 ).toLocaleString() } ) ,
        entry.fetchedAt ? I18n.fill( "weblists.fetched" , { when: Vocab.date( entry.fetchedAt ) } ) : I18n.get( "weblists.not_fetched" ) ];
      const button = ( key , tone , run , disabled ) => Dom.el( "button" , {
        class: "btn btn-sm " + tone , text: I18n.get( "weblists." + key ) ,
        attrs: Object.assign( { type: "button" } , disabled ? { disabled: "disabled" } : {} ) ,
        on: { click: run },
      } );
      box.appendChild( Dom.el( "li" , { class: "list-group-item d-flex justify-content-between align-items-center gap-2 flex-wrap" , children: [
        Dom.el( "div" , { class: "min-w-0" , children: [
          Dom.el( "div" , { class: "fw-semibold text-truncate" , text: entry.label || entry.url } ),
          Dom.el( "a" , { class: "small text-truncate d-block" , text: entry.url , attrs: { href: entry.url , target: "_blank" , rel: "noopener noreferrer" } } ),
          Dom.el( "div" , { class: "small text-body-secondary" , text: facts.join( " · " ) } ),
        ] } ),
        Dom.el( "div" , { class: "d-flex gap-1 flex-wrap" , children: [
          button( "show" , "btn-outline-primary" , () => this.show( entry ) , !entry.films ),
          button( "refresh" , "btn-outline-secondary" , () => this.refresh( entry ) , this.running ),
          button( "remove" , "btn-outline-danger" , () => this.remove( entry ) , this.running ),
        ] } ),
      ] } ) );
    } );
  },
};
