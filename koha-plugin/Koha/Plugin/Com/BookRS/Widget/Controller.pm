package Koha::Plugin::Com::BookRS::Widget::Controller;

# Routes under /api/v1/contrib/bookrs: recommendations, search, because,
# readers-like-you, genre, searched
#
# Who is asking is decided by Koha, not by this code and not by the
# browser. Koha's REST layer authenticates the request -- from the
# patron's OPAC session cookie, or from credentials -- before this
# method runs, and leaves the patron in the stash as koha.user. A
# request nobody is logged in for has no koha.user and is refused here.
#
# The borrower number does not leave Koha. It is turned into the keyed
# hash BookRS-Platform already uses for this patron's ratings (HMAC-
# SHA256 with the shared secret, first 32 hex characters -- the same
# function as bookrs/ingestion/circulation.py's patron_reference), and
# only that reference is sent, server to server, with the service token.
# The browser receives a list of books and nothing that identifies
# anyone.

use Modern::Perl;
use Mojo::Base 'Mojolicious::Controller';

use Digest::SHA qw(hmac_sha256_hex);
use Encode qw(encode_utf8);
use Mojo::UserAgent;

use C4::Context;
use Koha::Plugin::Com::BookRS::Widget;

sub patron_reference {
    my ( $borrowernumber, $secret ) = @_;
    return substr( hmac_sha256_hex( encode_utf8("$borrowernumber"), encode_utf8($secret) ), 0, 32 );
}

sub recommendations {
    my $c = shift->openapi->valid_input or return;
    return _ask( $c, '/patrons/me/recommendations', { limit => _limit( $c, 10 ), offset => _offset($c) },
        'Log in to see recommendations made for you.' );
}

# Where the next page starts, for "Show more": 0 to 199, as the platform
# pages at most 200 books.
sub _offset {
    my ($c) = @_;
    my $offset = $c->param('offset');
    $offset = 0 unless defined $offset && $offset =~ /^\d+$/;
    $offset = 199 if $offset > 199;
    return $offset;
}

# Search by meaning, reordered by this patron's taste. Same identity
# rules as above; the words go to the platform, the borrower number
# does not.
sub search {
    my $c = shift->openapi->valid_input or return;
    my $q = $c->param('q') // '';
    $q =~ s/^\s+|\s+$//g;
    unless ( length($q) >= 2 && length($q) <= 300 ) {
        return $c->render( status => 400, openapi => { error => 'Say in a few words what you are looking for.' } );
    }
    my %form = ( q => $q, limit => _limit( $c, 20 ), offset => _offset($c) );
    # The page's floor of closeness, a number from 0 to 1.
    my $floor = $c->param('min_score') // '';
    $form{min_score} = $floor if $floor =~ /^(0(\.\d+)?|1(\.0+)?)$/;
    # "Most read first", the patron's choice on the page; anything else
    # is the default, closest in meaning.
    $form{sort} = 'popular' if ( $c->param('sort') // '' ) eq 'popular';
    return _ask( $c, '/patrons/me/search', \%form, 'Log in to have results ordered for you.' );
}

# Books like the ones this patron rated highly: rows anchored on their
# liked books, newest first. Same identity rules as above.
sub because {
    my $c = shift->openapi->valid_input or return;
    my $anchors = $c->param('anchors');
    $anchors = 1 unless defined $anchors && $anchors =~ /^\d+$/;
    $anchors = 1 if $anchors < 1;
    $anchors = 3 if $anchors > 3;
    return _ask( $c, '/patrons/me/because', { limit => _limit( $c, 6 ), anchors => $anchors },
        'Log in to see books like the ones you have rated.' );
}

# Books liked by the readers whose taste is closest to this patron's.
# Same identity rules as above; paged like the recommendations.
sub readers_like_you {
    my $c = shift->openapi->valid_input or return;
    return _ask( $c, '/patrons/me/readers-like-you', { limit => _limit( $c, 6 ), offset => _offset($c) },
        'Log in to see what readers like you liked.' );
}

# Popular in a genre, without the books this patron rated: their
# favourite genre unless another is asked for. Same identity rules.
sub genre {
    my $c = shift->openapi->valid_input or return;
    my %form = ( limit => _limit( $c, 6 ), offset => _offset($c) );
    my $genre = $c->param('genre') // '';
    $genre =~ s/^\s+|\s+$//g;
    $form{genre} = substr( $genre, 0, 80 ) if length $genre;
    return _ask( $c, '/patrons/me/genre', \%form, 'Log in to see your favourite genre.' );
}

sub _limit {
    my ( $c, $default ) = @_;
    my $limit = $c->param('limit');
    $limit = $default unless defined $limit && $limit =~ /^\d+$/;
    $limit = 1  if $limit < 1;
    $limit = 24 if $limit > 24;
    return $limit;
}

sub _ask {
    my ( $c, $path, $form, $anonymous ) = @_;

    my $patron = $c->stash('koha.user');
    unless ($patron) {
        return $c->render( status => 401, openapi => { error => $anonymous } );
    }
    my $platform = _platform($c) or return;
    my ( $code, $json, $why ) = _call( $platform, $patron, $path, $form );
    return _answer( $c, $platform, $path, $code, $json, $why );
}

# The platform's address and secrets, or a 503 rendered (and undef) when
# the plugin is not configured.
sub _platform {
    my ($c) = @_;
    my $plugin = Koha::Plugin::Com::BookRS::Widget->new;
    my $api    = $plugin->retrieve_data('internal_api_url') // '';
    my $token  = $plugin->retrieve_data('service_token')    // '';
    my $secret = $plugin->retrieve_data('patron_secret')    // '';
    my $source = $plugin->retrieve_data('source_id')        // '';
    $api =~ s{\s+}{}g;
    $api =~ s{/+$}{};
    unless ( $api =~ m{^https?://} && length $token && length $secret && $source =~ /^\d+$/ ) {
        $c->render(
            status  => 503,
            openapi => { error => 'Personal recommendations are not configured in this catalogue.' }
        );
        return;
    }
    return { api => $api, token => $token, secret => $secret, source => $source };
}

# One request to the platform for this patron: (HTTP code, JSON, error).
sub _call {
    my ( $platform, $patron, $path, $form ) = @_;
    my $ua = Mojo::UserAgent->new( connect_timeout => 3, inactivity_timeout => 10, request_timeout => 15 );
    my %headers = (
        'X-BookRS-Token'  => $platform->{token},
        'X-BookRS-Patron' => patron_reference( $patron->borrowernumber, $platform->{secret} ),
        'Accept'          => 'application/json',
    );
    my $recent = eval { recent_ratings( $patron->borrowernumber ) } // '';
    $headers{'X-BookRS-Recent'} = $recent if length $recent;
    my $tx = $ua->get( "$platform->{api}$path" => \%headers => form => { %$form, source_id => $platform->{source} } );
    my $code = $tx->res->code // 0;
    my $json = $code ? eval { $tx->res->json } : undef;
    my $why  = $code ? undef : ( ( $tx->error // {} )->{message} // 'no response' );
    return ( $code, $json, $why );
}

sub _answer {
    my ( $c, $platform, $path, $code, $json, $why ) = @_;
    unless ($code) {
        $c->app->log->warn("BookRS: platform at $platform->{api} not reachable: $why");
        return $c->render(
            status  => 502,
            openapi => { error => 'The recommendation service could not be reached.' }
        );
    }

    if ( $code == 200 ) {
        $c->res->headers->cache_control('no-store, private');
        return $c->render( status => 200, openapi => $json );
    }

    # 503 from the platform means "not enabled" or "no model yet": pass
    # the reason on. Anything else is a fault between Koha and the
    # platform (a wrong token, a bad URL) and is logged, not shown.
    if ( $code == 503 ) {
        my $detail = eval { $json->{detail} } // 'Not available yet.';
        return $c->render( status => 503, openapi => { error => $detail } );
    }
    $c->app->log->warn("BookRS: platform answered HTTP $code for $path");
    return $c->render(
        status  => 502,
        openapi => { error => 'The recommendation service refused the request.' }
    );
}

# Because you searched: the patron's own latest catalogue searches, as
# Koha keeps them when EnableOPACSearchHistory is on (search_history,
# which the patron can clear from their account), each searched again by
# meaning for this patron, less the books they rated. Koha's own table,
# read by Koha's own code; only the words and the patron's hashed
# reference go to the platform, which keeps neither.
sub searched {
    my $c = shift->openapi->valid_input or return;
    my $patron = $c->stash('koha.user');
    unless ($patron) {
        return $c->render( status => 401, openapi => { error => 'Log in to see books like your searches.' } );
    }
    my $rows = $c->param('rows');
    $rows = 1 unless defined $rows && $rows =~ /^\d+$/;
    $rows = 1 if $rows < 1;
    $rows = 2 if $rows > 2;
    my $limit = _limit( $c, 6 );

    my ( @words, %seen );
    for my $desc ( recent_searches( $patron->borrowernumber ) ) {
        my $q = search_words($desc);
        next unless length($q) >= 3 && !$seen{ lc $q }++;
        push @words, $q;
        last if @words == $rows;
    }
    return $c->render( status => 200, openapi => { searches => 0, rows => [] } ) unless @words;

    my $platform = _platform($c) or return;
    my @out;
    for my $q (@words) {
        my ( $code, $json, $why ) = _call( $platform, $patron, '/patrons/me/search',
            { q => $q, limit => $limit, exclude_rated => 'true' } );
        return _answer( $c, $platform, '/patrons/me/search', $code, $json, $why ) unless $code == 200;
        push @out, { query => $q, reordered => $json->{reordered} ? Mojo::JSON->true : Mojo::JSON->false,
                     results => $json->{results} // [] };
    }
    $c->res->headers->cache_control('no-store, private');
    return $c->render( status => 200, openapi => { searches => scalar @words, rows => \@out } );
}

# The patron's own ratings of the last day, newest first, as
# "biblionumber:stars:unixtime" joined by commas (at most 200). The
# platform's copy of the ratings is refreshed every 10 minutes; these let
# a rating given since count on the patron's next page. Read from Koha's
# own table, by its key (borrowernumber), and never written anywhere.
sub recent_ratings {
    my ($borrowernumber) = @_;
    my $rows = C4::Context->dbh->selectall_arrayref(
        q{SELECT biblionumber, rating_value, UNIX_TIMESTAMP(timestamp) FROM ratings
          WHERE borrowernumber = ? AND timestamp >= NOW() - INTERVAL 1 DAY
          ORDER BY timestamp DESC LIMIT 200},
        undef, $borrowernumber
    );
    return join ',', map { join ':', $_->[0], $_->[1], int( $_->[2] // 0 ) }
        grep { $_->[1] && $_->[1] =~ /^[1-5]$/ } @{ $rows // [] };
}

# The patron's catalogue searches, newest first, as Koha described them
# ("kw,wrdl: a boy wizard school,").
sub recent_searches {
    my ($borrowernumber) = @_;
    my $rows = C4::Context->dbh->selectcol_arrayref(
        q{SELECT query_desc FROM search_history WHERE userid = ? AND type = 'biblio' ORDER BY time DESC, id DESC LIMIT 50},
        undef, $borrowernumber
    );
    return @{ $rows // [] };
}

# Koha's search index names, as they lead each part of a search's
# description. Only these are stripped: "Harry Potter: A History" keeps
# its colon.
my $INDEX = qr/(?:kw|ti|au|su|su-[a-z]+|se|pb|pl|yr|nb|ns|ln|an|at|bc|lcn|callnum|cn-[a-z]+|ccode|itype|mc-[a-z]+)/;

# The words of a search, without Koha's index names ("kw,wrdl:", "ti,phr:",
# "su-to:"), quotes, or the trailing comma: "a boy wizard school".
sub search_words {
    my ($desc) = @_;
    my $q = $desc // '';
    $q =~ s/(?:^|\s)$INDEX(?:,[\w-]+)*:\s*/ /g;
    $q =~ s/["\x{201C}\x{201D}]/ /g;
    $q =~ s/[,;\s]+$//;
    $q =~ s/^\s+//;
    $q =~ s/\s+/ /g;
    return substr( $q, 0, 300 );
}

1;
